import math

import cv2
import numpy as np

from ..models import ScreenObservation, Slot, Tap, Verification
from .base import VisualPolicy


class TargetPolicy(VisualPolicy):
    def __init__(self, threshold: float = 2, dwell_ms: int = 80):
        self.threshold = threshold
        self.dwell_ms = dwell_ms

    def decide(self, obs: ScreenObservation, slot: Slot) -> Tap | None:
        if obs.target is None:
            return None
        x, y = obs.target
        w, h = slot.screen_resolution
        return Tap(
            phone_id=slot.slot_id, pixel_xy=(x * w / 360, y * h / 800), dwell_ms=self.dwell_ms
        )

    def verify(self, before: ScreenObservation, after: ScreenObservation) -> Verification:
        # Static ring. The up event changes just the numeric suffix of the header.
        if not before.target or not after.target or math.dist(before.target, after.target) > 5:
            return Verification(False, "unstable_target")
        gray = [cv2.cvtColor(o.image, cv2.COLOR_BGR2GRAY) for o in (before, after)]
        # Two shipped layouts: inline monospace label, or a right-aligned counter.
        # 右对齐布局只比较末两位，避免空白和前缀稀释相似数字的变化。
        for x, y, r, b in ((136, 19, 176, 43), (315, 46, 337, 66), (295, 42, 340, 68)):
            left, right = (im[y:b, x:r] for im in gray)
            if any(np.count_nonzero(p < 180) < 10 or p.mean() < 155 for p in (left, right)):
                continue
            delta = cv2.absdiff(left, right)
            # Reject motion or occlusion of the label immediately before the digits.
            prefix = cv2.absdiff(gray[0][y:b, x - 52 : x], gray[1][y:b, x - 52 : x])
            changed = int(np.count_nonzero(delta > 48))
            if (
                changed >= 8
                and delta.mean() >= self.threshold
                and prefix.mean() < max(3, delta.mean() * 0.5)
            ):
                return Verification(True, "tap_counter", (x, y, r, b), changed)
        return Verification(False, "counter_unchanged")
