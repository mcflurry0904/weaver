from itertools import pairwise
from statistics import median

import cv2
import numpy as np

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
            start_px=(w * 0.6, h * 0.63),
            end_px=(w * 0.6, h * 0.37),
        )

    def verify(self, before: ScreenObservation, after: ScreenObservation) -> Verification:
        # 只比较同一画布上重复出现的标题，位移窗口随实际滑动距离变化。
        height = before.image.shape[0]
        if before.image.shape != after.image.shape or min(len(before.cards), len(after.cards)) < 2:
            return Verification(False, "no_scroll")
        # 短屏上滑动距离可能只比一张卡片略长，按实测标题间隔核对余量。
        pitch = median(b - a for a, b in pairwise(before.cards))
        residuals = (height * 0.26 - pitch, height * 0.30 - pitch)
        shifts = [
            a - b
            for a in before.cards
            for b in after.cards
            if height / 16 < a - b < height * 5 / 32
            or (
                height * 0.03 < a - b <= height / 16
                and any(abs(a - b - res) < 5 for res in residuals)
            )
        ]
        for d in shifts:
            cluster = [s for s in shifts if abs(d - s) < 5]
            if len(cluster) >= 2:
                return Verification(True, "card_phase", shift_px=sum(cluster) / len(cluster))
        # 相位折叠接近整数倍卡片周期时，核对对齐卡片的序号区域是否发生显著像素变化。
        aligned = [(a, b) for a in before.cards for b in after.cards if abs(a - b) <= 6]
        if len(aligned) >= 2:
            gray_b = cv2.cvtColor(before.image, cv2.COLOR_BGR2GRAY)
            gray_a = cv2.cvtColor(after.image, cv2.COLOR_BGR2GRAY)
            changed_cards = 0
            for row_b, row_a in aligned:
                yb, ya = round(row_b), round(row_a)
                y0_b, y1_b = max(0, yb - 10), min(height, yb + 10)
                y0_a, y1_a = max(0, ya - 10), min(height, ya + 10)
                span = min(y1_b - y0_b, y1_a - y0_a)
                if span < 6:
                    continue
                prefix_delta = cv2.absdiff(
                    gray_b[y0_b : y0_b + span, 38:102], gray_a[y0_a : y0_a + span, 38:102]
                )
                num_delta = cv2.absdiff(
                    gray_b[y0_b : y0_b + span, 102:175], gray_a[y0_a : y0_a + span, 102:175]
                )
                if (
                    int(np.count_nonzero(num_delta > 40)) >= 6
                    and num_delta.mean() >= 2.0
                    and prefix_delta.mean() < max(3.0, num_delta.mean() * 0.6)
                ):
                    changed_cards += 1
            if changed_cards >= 2:
                return Verification(
                    True,
                    "card_phase",
                    shift_px=float(max(1, round(height * 0.26 / pitch)) * pitch),
                )
        return Verification(False, "no_scroll")
