import cv2
import numpy as np

from ..models import ScreenObservation, Slot, Tap
from .base import VisualPolicy


class TargetPolicy(VisualPolicy):
    def __init__(self, threshold: float = 2, dwell_ms: int = 450):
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

    def verify(self, before: ScreenObservation, after: ScreenObservation) -> bool:
        if before.target is None:
            return False
        x, y = map(round, before.target)
        roi = np.s_[y - 21 : y + 22, x - 21 : x + 22]
        a, b = before.image[roi], after.image[roi]
        diff = cv2.absdiff(a, b)
        blue, green, red = cv2.split(b)
        # The shaded mechanical tip also turns dark red. Look for the brighter screen ink.
        mark = ((red > 195) & (green < 100) & (blue < 100)) | (
            (blue > 180) & (red < 120) & (green < 155)
        )
        return bool(
            diff.mean() >= self.threshold and np.count_nonzero(mark & (diff.max(axis=2) > 45)) >= 12
        )
