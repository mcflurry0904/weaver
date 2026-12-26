from itertools import pairwise
from statistics import median

from ..models import ScreenObservation, Slot, Swipe, Verification
from .base import VisualPolicy


class FeedPolicy(VisualPolicy):
    def decide(self, obs: ScreenObservation, slot: Slot) -> Swipe | None:
        if len(obs.cards) < 2:
            return None
        w, h = slot.screen_resolution
        # Omit explicit duration: the planner clamps its profile to feasible segment speeds.
        return Swipe(
            phone_id=slot.slot_id,
            start_px=(w * 0.6, h * 0.65),
            end_px=(w * 0.6, h * 0.35),
        )

    def verify(self, before: ScreenObservation, after: ScreenObservation) -> Verification:
        # 只比较同一画布上重复出现的标题，位移窗口随实际滑动距离变化。
        height = before.image.shape[0]
        if (
            before.image.shape != after.image.shape
            or min(len(before.cards), len(after.cards)) < 2
            or before.cards == after.cards
        ):
            return Verification(False, "no_scroll")
        # 短屏上滑动距离可能只比一张卡片略长，按实测标题间隔核对余量。
        pitch = median(b - a for a, b in pairwise(before.cards))
        residual = height * 0.30 - pitch
        shifts = [
            a - b
            for a in before.cards
            for b in after.cards
            if height / 16 < a - b < height * 5 / 32
            or (height * 0.04 < a - b <= height / 16 and abs(a - b - residual) < 5)
        ]
        for d in shifts:
            cluster = [s for s in shifts if abs(d - s) < 5]
            if len(cluster) >= 2:
                return Verification(True, "card_phase", shift_px=sum(cluster) / len(cluster))
        return Verification(False, "no_scroll")
