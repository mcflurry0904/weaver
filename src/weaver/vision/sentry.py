import asyncio
from collections.abc import AsyncIterator

import cv2
import numpy as np

from ..clients.camera import CameraClient, now_ms
from ..config import WeaverConfig
from ..models import Camera, CameraFrame, Image, Slot
from .geometry import Matrix, project, rectify


class SentryWatcher:
    def __init__(self, config: WeaverConfig):
        self.config = config
        self.previous: dict[str, Image] = {}
        self.last_ms = -1

    def occluded(self, frame: CameraFrame, slot: Slot) -> bool:
        ys = [p[1] for p in slot.calibration_points.physical_mm]
        pad = self.config.beam_margin_mm
        scale, offset = self.config.beam_projection
        head_y = frame.gantry_mm[1]
        beam_y = scale * head_y + offset
        return min(head_y, beam_y) <= max(ys) + pad and max(head_y, beam_y) >= min(ys) - pad

    async def watch(
        self, client: CameraClient, camera: Camera, slots: list[Slot], img_to_mm: Matrix, trace: str
    ) -> AsyncIterator[dict[str, float]]:
        """Sample while the hand is busy. Never replay missed ticks after a slow frame."""
        interval = 1 / self.config.sentry_hz
        while True:
            await asyncio.sleep(max(0, interval - (now_ms() - self.last_ms) / 1000))
            frame = await client.wait(camera, now_ms(), trace)
            changes = self.update(frame, slots, img_to_mm)
            if changes:
                yield changes

    def update(self, frame: CameraFrame, slots: list[Slot], img_to_mm: Matrix) -> dict[str, float]:
        if self.last_ms >= 0 and frame.timestamp_ms - self.last_ms < 1000 / self.config.sentry_hz:
            return {}
        self.last_ms = frame.timestamp_ms
        changed = {}
        inverse = np.linalg.inv(img_to_mm)
        for slot in slots:
            if self.occluded(frame, slot):
                continue
            corners = project(inverse, slot.calibration_points.physical_mm)
            roi = rectify(frame.image, corners, (90, 200))
            gray = np.asarray(cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY), np.uint8)
            old = self.previous.get(slot.slot_id)
            self.previous[slot.slot_id] = gray
            if old is not None:
                score = float(cv2.absdiff(old, gray).mean())
                if score >= self.config.diff_threshold:
                    changed[slot.slot_id] = score
        return changed
