import asyncio
import math
from collections.abc import AsyncIterator, Callable

import cv2
import numpy as np

from ..clients.camera import CameraClient, now_ms
from ..config import WeaverConfig
from ..models import Camera, CameraFrame, DriftResult, Image, Point, Quad, Slot
from .geometry import Matrix, canvas_size, project, rectify


class SentryWatcher:
    def __init__(self, config: WeaverConfig):
        self.config = config
        self.previous: dict[str, Image] = {}
        self.last_ms = -1
        self.scores: dict[str, float] = {}
        self.readings: dict[str, DriftResult] = {}
        self.on_frame: Callable[[CameraFrame, list[Slot], Matrix | None, bool], None] | None = None

    def beam_band(self, gantry_mm: Point) -> Quad:
        """横梁全宽遮挡区，显示和避障共用同一投影与安全余量。"""
        scale, offset = self.config.beam_projection
        beam_y = scale * gantry_mm[1] + offset
        center = (beam_y + gantry_mm[1]) / 2
        lo = min(beam_y, center) - self.config.beam_margin_mm
        hi = max(beam_y, center) + self.config.beam_margin_mm
        width = self.config.workspace_mm[0]
        return ((0, lo), (width, lo), (width, hi), (0, hi))

    def occluded_at(self, gantry_mm: Point, slot: Slot) -> bool:
        xs = [p[0] for p in slot.calibration_points.physical_mm]
        ys = [p[1] for p in slot.calibration_points.physical_mm]
        pad = self.config.beam_margin_mm
        scale, offset = self.config.beam_projection
        head_x, head_y = gantry_mm
        beam_y = scale * head_y + offset
        # 横梁横跨整个机柜宽度，按投影区间检查全宽遮挡。
        band = self.beam_band(gantry_mm)
        if band[0][1] < max(ys) and band[2][1] > min(ys):
            return True
        # 压头与手眼支架仅遮挡自身 X 附近区域，按视角视差投影校验。
        cx = self.config.workspace_mm[0] / 2
        cy = self.config.workspace_mm[1] / 2
        proj_x = cx + (head_x - cx) * scale
        x_hit = min(head_x, proj_x) < max(xs) + pad and max(head_x, proj_x) > min(xs) - pad
        y_hit = min(head_y, beam_y) < max(ys) + pad and max(head_y, beam_y) > min(ys) - pad
        if x_hit and y_hit:
            return True
        # 滑车主体与前挂 hand 相机的 3D 透视投影包络。
        if self.config.hand is not None or scale > 1.05:
            dx_cam = self.config.hand.offset_mm[0] if self.config.hand else 0.0
            dy_cam = self.config.hand.offset_mm[1] if self.config.hand else 45.2
            cam_x0 = head_x + min(0.0, dx_cam) - 28.0
            cam_x1 = head_x + max(0.0, dx_cam) + 28.0
            cam_y0 = head_y + min(0.0, dy_cam) - 10.0
            cam_y1 = head_y + max(0.0, dy_cam) + 24.0
            s_lo = 1.0 + 0.4 * max(0.0, scale - 1.0)
            s_hi = max(1.0, scale)
            px_vals = [cx + (x - cx) * s for x in (cam_x0, cam_x1) for s in (s_lo, s_hi)]
            py_vals = [cy + (y - cy) * s for y in (cam_y0, cam_y1) for s in (s_lo, s_hi)]
            cam_pad = 4.0
            if (
                min(px_vals) < max(xs) + cam_pad
                and max(px_vals) > min(xs) - cam_pad
                and min(py_vals) < max(ys) + cam_pad
                and max(py_vals) > min(ys) - cam_pad
            ):
                return True
        return False

    def occluded(self, frame: CameraFrame, slot: Slot) -> bool:
        return self.occluded_at(frame.gantry_mm, slot)

    def park_point(
        self,
        slots: list[Slot],
        *,
        near_mm: Point | None = None,
        from_mm: Point | None = None,
    ) -> Point:
        w, h = self.config.workspace_mm

        def is_clear(pt: Point) -> bool:
            return (
                0 <= pt[0] <= w
                and 0 <= pt[1] <= h
                and not any(self.occluded_at(pt, s) for s in slots)
            )

        right_clear = all(w - p[0] >= 30.0 for s in slots for p in s.calibration_points.physical_mm)
        if near_mm is None:
            candidates: list[Point] = [
                self.config.park_mm,
                (0.0, 0.0),
                *((w, 0.0) for _ in (1,) if right_clear),
                (w, 0.0),
                (0.0, h),
                (w, h),
            ]
            for pt in candidates:
                if is_clear(pt):
                    return pt
            return self.config.park_mm

        # 严禁停入台面中间列缝或前后排过道，仅从工作区外缘安全角点按最短行程择优。
        primary: list[Point] = []
        if self.config.park_mm[1] == 0.0 and self.config.park_mm[0] in (0.0, w):
            primary.append(self.config.park_mm)
        if (0.0, 0.0) not in primary:
            primary.append((0.0, 0.0))
        if right_clear and (w, 0.0) not in primary:
            primary.append((w, 0.0))
        valid_primary = [pt for pt in primary if is_clear(pt)]
        origin = from_mm or near_mm
        if valid_primary:
            return min(valid_primary, key=lambda pt: math.dist(origin, pt) + math.dist(pt, near_mm))
        fallback = [pt for pt in ((w, 0.0), (0.0, h), (w, h)) if is_clear(pt)]
        if fallback:
            return min(fallback, key=lambda pt: math.dist(origin, pt) + math.dist(pt, near_mm))
        return self.config.park_mm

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

    def update(
        self,
        frame: CameraFrame,
        slots: list[Slot],
        img_to_mm: Matrix | None,
        *,
        reset: bool = False,
    ) -> dict[str, float]:
        if reset:
            self.previous.clear()
            self.last_ms = -1
        changed = {}
        if img_to_mm is not None and (
            self.last_ms < 0 or frame.timestamp_ms - self.last_ms >= 1000 / self.config.sentry_hz
        ):
            changed = self._sample(frame, slots, img_to_mm)
        # 相机帧和偏移一直更新，差分和 SSE 各自限频。
        if self.on_frame:
            self.on_frame(frame, slots, img_to_mm, reset)
        return changed

    def _sample(self, frame: CameraFrame, slots: list[Slot], img_to_mm: Matrix) -> dict[str, float]:
        self.last_ms = frame.timestamp_ms
        self.scores.clear()
        changed = {}
        inverse = np.linalg.inv(img_to_mm)
        for slot in slots:
            if self.occluded(frame, slot):
                continue
            corners = project(inverse, slot.calibration_points.physical_mm)
            roi = rectify(frame.image, corners, canvas_size(slot.screen_resolution, 90))
            gray = np.asarray(cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY), np.uint8)
            old = self.previous.get(slot.slot_id)
            self.previous[slot.slot_id] = gray
            if old is not None and old.shape == gray.shape:
                score = float(cv2.absdiff(old, gray).mean())
                self.scores[slot.slot_id] = score
                if score >= self.config.diff_threshold:
                    changed[slot.slot_id] = score
        return changed
