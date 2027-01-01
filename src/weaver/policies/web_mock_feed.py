import math
import random
from itertools import pairwise
from statistics import median

import cv2
import numpy as np

from ..models import Point, ScreenObservation, Slot, Swipe, Verification
from ..vision.geometry import homography, project
from .base import VisualPolicy

SWIPE_MIN_MM_S = 52.0
SWIPE_MAX_MM_S = 82.5
SWIPE_FLOOR_MS = 380.0
SWIPE_CEIL_MS = 680.0


class FeedPolicy(VisualPolicy):
    def __init__(self, *, seed: int | None = None) -> None:
        self.random = random.Random(seed)

    def _sample_duration_ms(self, slot: Slot, start_px: Point, end_px: Point) -> float:
        cal = slot.calibration_points
        pts_mm = project(homography(cal.pixel, cal.physical_mm), [start_px, end_px])
        stroke_mm = float(np.linalg.norm(pts_mm[1] - pts_mm[0]))
        speed_lo = 1000.0 * stroke_mm / SWIPE_MAX_MM_S
        speed_hi = 1000.0 * stroke_mm / SWIPE_MIN_MM_S
        if speed_hi >= SWIPE_FLOOR_MS + 40.0:
            lo = max(SWIPE_FLOOR_MS, speed_lo)
            hi = min(SWIPE_CEIL_MS, speed_hi)
        else:
            lo = max(120.0, speed_lo)
            hi = max(lo, min(SWIPE_CEIL_MS, speed_hi))
        center = math.sqrt(lo * hi)
        sigma = max(0.04, (math.log(hi) - math.log(lo)) * 0.24)
        sample = center * math.exp(self.random.gauss(0.0, sigma))
        return round(min(hi, max(lo, sample)), 1)

    def decide(self, obs: ScreenObservation, slot: Slot) -> Swipe | None:
        if len(obs.cards) < 2:
            return None
        w, h = slot.screen_resolution
        start_px: Point = (w * 0.6, h * 0.63)
        end_px: Point = (w * 0.6, h * 0.37)
        return Swipe(
            phone_id=slot.slot_id,
            start_px=start_px,
            end_px=end_px,
            duration_ms=self._sample_duration_ms(slot, start_px, end_px),
        )

    def verify(self, before: ScreenObservation, after: ScreenObservation) -> Verification:
        # 只比较同一画布上重复出现的标题，位移窗口随实际滑动距离变化。
        height = before.image.shape[0]
        if before.image.shape != after.image.shape or min(len(before.cards), len(after.cards)) < 2:
            return Verification(False, "no_scroll")
        # 短屏上滑动距离可能只比一张卡片略长，按实测标题间隔核对余量。
        pitch = median(b - a for a, b in pairwise(before.cards))
        if pitch <= 0:
            return Verification(False, "no_scroll")
        noise_floor = 8.0
        low = max(18.0, height * 0.03)
        high = min(height * 5 / 32, pitch - max(12.0, height * 0.02))
        res_tol = max(20.0, 0.18 * pitch)

        def near_expected(delta: float) -> bool:
            return any(
                abs(k * pitch + delta - height * 0.26) <= res_tol
                or abs(k * pitch + delta - height * 0.30) < 5.0
                for k in (0, 1, 2)
            )

        pairs = [
            (i, j, a - b)
            for i, a in enumerate(before.cards)
            for j, b in enumerate(after.cards)
            if noise_floor < a - b < high
            and (low < a - b <= pitch * 0.6 or near_expected(a - b))
        ]
        best_cluster: list[tuple[int, int, float]] = []
        for _, _, d in pairs:
            cluster = [item for item in pairs if abs(d - item[2]) <= 5.0]
            if (
                len({i for i, _, _ in cluster}) >= 2
                and len({j for _, j, _ in cluster}) >= 2
                and len(cluster) > len(best_cluster)
            ):
                best_cluster = cluster
        if best_cluster:
            return Verification(
                True, "card_phase", shift_px=sum(s for _, _, s in best_cluster) / len(best_cluster)
            )
        # 相位折叠接近整数倍卡片周期时，核对对齐卡片的序号区域是否发生显著像素变化。
        aligned = [
            (i, j, a, b)
            for i, a in enumerate(before.cards)
            for j, b in enumerate(after.cards)
            if abs(a - b) <= noise_floor
        ]
        if len(aligned) >= 2:
            gray_b = cv2.cvtColor(before.image, cv2.COLOR_BGR2GRAY)
            gray_a = cv2.cvtColor(after.image, cv2.COLOR_BGR2GRAY)
            changed_b: set[int] = set()
            changed_a: set[int] = set()
            for i, j, row_b, row_a in aligned:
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
                    and prefix_delta.mean() < min(num_delta.mean(), max(3.0, num_delta.mean() * 0.6))
                ):
                    changed_b.add(i)
                    changed_a.add(j)
            if len(changed_b) >= 2 and len(changed_a) >= 2:
                return Verification(
                    True,
                    "card_phase",
                    shift_px=float(max(1, round(height * 0.26 / pitch)) * pitch),
                )
        visual = _verify_visual_scroll(before.image, after.image)
        if visual is not None:
            return visual
        return Verification(False, "no_scroll")


def _verify_visual_scroll(before: np.ndarray, after: np.ndarray) -> Verification | None:
    if before.shape != after.shape:
        return None
    h, w = before.shape[:2]
    if h < 200 or w < 100:
        return None
    vp_y0, vp_y1 = int(0.15 * h), int(0.86 * h)
    x0, x1 = int(0.08 * w), int(0.92 * w)
    if float(cv2.absdiff(before[vp_y0:vp_y1, x0:x1], after[vp_y0:vp_y1, x0:x1]).mean()) < 3.0:
        return None
    t_y0, t_y1 = int(0.44 * h), int(0.80 * h)
    tpl = before[t_y0:t_y1, x0:x1]
    if float(np.std(tpl)) < 10.0:
        return None
    s_y0, s_y1 = int(0.12 * h), int(0.82 * h)
    search = after[s_y0:s_y1, x0:x1]
    res = cv2.matchTemplate(search, tpl, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, max_loc = cv2.minMaxLoc(res)
    shift_px = float(t_y0 - (s_y0 + max_loc[1]))
    zero_idx = t_y0 - s_y0
    zero_val = float(res[zero_idx, 0]) if 0 <= zero_idx < res.shape[0] else 0.0
    if (
        max_val >= 0.65
        and max_val >= zero_val + 0.12
        and max(18.0, 0.04 * h) <= shift_px <= 0.45 * h
    ):
        return Verification(True, "visual_scroll", shift_px=shift_px)
    return None
