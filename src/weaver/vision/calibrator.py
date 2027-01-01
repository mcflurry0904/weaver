import math
from collections.abc import Iterable, Iterator
from itertools import permutations

import cv2
import numpy as np

from ..clients.gateway import GatewayClient
from ..config import WeaverConfig
from ..models import CalibrationPoints, CameraFrame, DriftResult, Image, Slot
from .geometry import Matrix, homography, ordered, project, rectangle
from .sentry import SentryWatcher


class UnsafeCalibration(ValueError):
    """No trustworthy screen correspondence or physically implausible shape."""


class OrientationAnomaly(UnsafeCalibration):
    code = "ORIENTATION_ANOMALY"

    def __init__(self, slot_id: str, reason: str):
        self.slot_id = slot_id
        super().__init__(f"{self.code} [{slot_id}] {reason}")


def edge_fit(points: Matrix, seed: Matrix) -> Matrix:
    # Intersect fitted edge interiors to recover rounded or missing corner tips.
    lines = []
    for a, b in zip(seed, np.roll(seed, -1, axis=0), strict=True):
        axis = b - a
        t = (points - a) @ axis / (axis @ axis)
        distance = np.linalg.norm(points - a - t[:, None] * axis, axis=1)
        samples = points[(t > 0.16) & (t < 0.84) & (distance < max(4, np.linalg.norm(axis) * 0.08))]
        if len(samples) < 8:
            raise UnsafeCalibration("insufficient edge support")
        vx, vy, x, y = cv2.fitLine(
            samples.astype(np.float32), cv2.DIST_HUBER, 0, 0.01, 0.01
        ).flatten()
        lines.append([-vy, vx, vy * x - vx * y])
    intersections = np.cross(np.roll(lines, 1, axis=0), lines)
    if np.any(abs(intersections[:, 2]) < 0.1):
        raise UnsafeCalibration("parallel adjacent edges")
    return np.asarray(intersections[:, :2] / intersections[:, 2:], np.float64)


def screen_passes(image: Image) -> Iterator[list[Matrix]]:
    mask = cv2.inRange(image, (215, 215, 215), (255, 255, 255))
    kernel = np.ones((3, 3), np.uint8)
    # 优先不带膨胀的原掩膜与开运算，避免极窄黑边被闭运算跨过而与底板透光滑槽粘连。
    yield _outlines(np.asarray(mask, np.uint8))
    opened = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
    yield _outlines(np.asarray(opened, np.uint8))
    bright = cv2.inRange(image, (245, 245, 245), (255, 255, 255))
    yield _outlines(np.asarray(bright, np.uint8))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    yield _outlines(np.asarray(closed, np.uint8))
    # 彩色/深色魔法布屏幕兜底：按亮度或饱和度分割屏幕发光区。
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    lit_hi = np.where((gray >= 145) | ((hsv[:, :, 1] >= 50) & (hsv[:, :, 2] >= 120)), 255, 0).astype(
        np.uint8
    )
    yield _outlines(lit_hi, min_fill=0.85)
    opened_lit_hi = cv2.morphologyEx(lit_hi, cv2.MORPH_OPEN, kernel)
    yield _outlines(np.asarray(opened_lit_hi, np.uint8), min_fill=0.85)
    lit = np.where((gray >= 110) | ((hsv[:, :, 1] >= 40) & (hsv[:, :, 2] >= 75)), 255, 0).astype(
        np.uint8
    )
    # 白底彩色卡片场景：保留精确白色外轮廓，用发光区掩膜检查内部填充率，避开外侧夹爪反光。
    yield _outlines(np.asarray(mask, np.uint8), min_fill=0.85, fill_mask=lit)
    yield _outlines(np.asarray(opened, np.uint8), min_fill=0.85, fill_mask=lit)
    yield _outlines(lit, min_fill=0.85)
    opened_lit = cv2.morphologyEx(lit, cv2.MORPH_OPEN, kernel)
    yield _outlines(np.asarray(opened_lit, np.uint8), min_fill=0.85)
    opened_lit_5 = cv2.morphologyEx(lit, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    yield _outlines(np.asarray(opened_lit_5, np.uint8), min_fill=0.85)
    # 浅色外框包住大面积深色内面板（如真安卓打地鼠/画布）：要求内环亮区封闭，
    # 且核心区含丰富 UI 纹理/无纯黑遮挡，排除死黑横梁或空洞边框。
    lit_170 = np.where((gray >= 170) | ((hsv[:, :, 1] >= 40) & (hsv[:, :, 2] >= 140)), 255, 0).astype(
        np.uint8
    )
    gray_u8 = np.asarray(gray, np.uint8)
    yield _outlines(lit_170, min_fill=0.45, min_ring_fill=0.82, src_gray=gray_u8)
    opened_lit_170 = cv2.morphologyEx(lit_170, cv2.MORPH_OPEN, kernel)
    yield _outlines(
        np.asarray(opened_lit_170, np.uint8), min_fill=0.45, min_ring_fill=0.82, src_gray=gray_u8
    )


class CachedPasses:
    """按需惰性计算并缓存同一帧的屏幕分割候选，避免多数槽位在首轮命中时白跑后续高开销通道。"""

    def __init__(self, image: Image):
        self._it = iter(screen_passes(image))
        self._cache: list[list[Matrix]] = []

    def __iter__(self) -> Iterator[list[Matrix]]:
        idx = 0
        while True:
            if idx < len(self._cache):
                yield self._cache[idx]
            else:
                try:
                    nxt = next(self._it)
                except StopIteration:
                    return
                self._cache.append(nxt)
                yield nxt
            idx += 1


def _outlines(
    mask: Image,
    *,
    min_fill: float = 0.9,
    fill_mask: Image | None = None,
    min_ring_fill: float | None = None,
    src_gray: Image | None = None,
) -> list[Matrix]:
    contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)
    min_area = max(600.0, mask.size * 0.003)
    check_mask = mask if fill_mask is None else fill_mask
    result = []
    for c in contours:
        # RETR_LIST 保留白底板内的亮屏。排除反向的孔洞轮廓（黑机身、夹具外沿）。
        area = -cv2.contourArea(c, oriented=True)
        if area < min_area:
            continue
        x, y, w, h = cv2.boundingRect(c)
        if min(x, y) <= 0 or x + w >= mask.shape[1] or y + h >= mask.shape[0]:
            continue
        (_, _), (rw, rh), _ = cv2.minAreaRect(c)
        short_side, long_side = min(rw, rh), max(rw, rh)
        # 按手机屏幕几何先验滤除细长透光导向槽、穿线槽和正方螺孔。
        if short_side < 24 or long_side <= 0 or not (0.28 <= short_side / long_side <= 0.85):
            continue
        hull = cv2.convexHull(c)
        if area < 0.88 * (rw * rh) or area < 0.95 * cv2.contourArea(hull):
            continue
        poly = cv2.approxPolyDP(hull, 0.025 * cv2.arcLength(hull, True), True)
        if len(poly) != 4 or not cv2.isContourConvex(poly):
            continue
        try:
            quad = edge_fit(c.reshape(-1, 2).astype(np.float64), ordered(poly))
        except UnsafeCalibration:
            continue
        interior = np.zeros((h, w), np.uint8)
        cv2.drawContours(interior, [c], -1, 255, -1, offset=(-x, -y))
        if cv2.mean(check_mask[y : y + h, x : x + w], mask=interior)[0] < min_fill * 255:
            continue
        if min_ring_fill is not None:
            ksize = max(5, min(15, int(min(w, h) * 0.09) | 1))
            eroded = cv2.erode(
                interior,
                np.ones((ksize, ksize), np.uint8),
                borderType=cv2.BORDER_CONSTANT,
                borderValue=0,
            )
            ring = cv2.subtract(interior, eroded)
            if (
                np.count_nonzero(ring) == 0
                or cv2.mean(check_mask[y : y + h, x : x + w], mask=ring)[0] < min_ring_fill * 255
            ):
                continue
            if src_gray is not None:
                core_pixels = src_gray[y : y + h, x : x + w][eroded > 0]
                if (
                    core_pixels.size == 0
                    or float(np.mean(core_pixels <= 5)) >= 0.02
                    or float(core_pixels.std()) < 18.0
                ):
                    continue
        if abs(cv2.contourArea(quad.astype(np.float32)) / area - 1) < 0.055:
            result.append(quad)
    return result


def expand(q: Matrix, margin: float) -> Matrix:
    horizontal = q[[1, 1, 2, 2]] - q[[0, 0, 3, 3]]
    vertical = q[[3, 2, 2, 3]] - q[[0, 1, 1, 0]]

    def unit(v: Matrix) -> Matrix:
        return np.asarray(v / np.linalg.norm(v, axis=1)[:, None], np.float64)

    return np.asarray(
        q
        + margin
        * (unit(horizontal) * [[-1], [1], [1], [-1]] + unit(vertical) * [[-1], [-1], [1], [1]]),
        np.float64,
    )


def metrics(points: Matrix) -> tuple[float, float, float]:
    edges = np.roll(points, -1, axis=0) - points
    lengths = np.linalg.norm(edges, axis=1)
    if not np.isfinite(points).all() or np.min(lengths) < 1:
        raise UnsafeCalibration("invalid edge")
    vectors = edges / lengths[:, None]
    determinants = np.linalg.det(np.stack([vectors, np.roll(vectors, -1, axis=0)], axis=1))
    if np.min(determinants) < 0.985 or np.max(abs(lengths[:2] / lengths[2:] - 1)) > 0.05:
        raise UnsafeCalibration("skewed or inverted screen")
    axis = vectors[0] - vectors[2]
    angle = math.degrees(math.atan2(axis[1], axis[0]))
    return cv2.contourArea(points.astype(np.float32)), float(lengths[0] / lengths[1]), angle


def fit_rigid(old: Matrix, measured: Matrix) -> Matrix:
    """Least-squares rotation and translation of a phone with unchanged dimensions.

    Bright pixels end inside the bezel. Their distances to the centre can shrink
    differently on each axis. Opposite edges still constrain the centre and yaw.
    """
    source = old - old.mean(axis=0)
    center = measured.mean(axis=0)
    target = measured - center
    dot = float(np.sum(source * target))
    cross = float(np.sum(source[:, 0] * target[:, 1] - source[:, 1] * target[:, 0]))
    rotation = np.array([[dot, cross], [-cross, dot]]) / math.hypot(dot, cross)
    return np.asarray(source @ rotation + center, np.float64)


class DriftCalibrator:
    def __init__(self, config: WeaverConfig):
        self.config = config
        self.watcher = SentryWatcher(config)
        ref = config.references
        self.img_to_mm = homography(ref.pixel, ref.physical_mm) if ref else None
        self.bezel_mm: float = config.bezel_mm
        self.ready = False
        self.active_slot_id: str | None = None
        self.misses: dict[str, int] = {}

    def record_tap(self, key: str, hit: bool) -> bool:
        self.misses[key] = 0 if hit else self.misses.get(key, 0) + 1
        return self.misses[key] >= self.config.miss_limit

    def _upright(self, slot: Slot, aspect: float, yaw: float) -> None:
        w, h = slot.screen_resolution
        if w >= h or aspect >= 1:
            raise OrientationAnomaly(slot.slot_id, "expected upright portrait")
        if abs(yaw) > self.config.max_auto_yaw_deg + 1e-9:
            raise OrientationAnomaly(slot.slot_id, f"yaw {yaw:.3f} deg outside automatic range")

    def _check_marker(self, frame: CameraFrame, slot: Slot, quad: Matrix) -> None:
        # 白色矩形本身没有上下之分。只校验该槽明确配置的顶部暗标记。
        marker = self.config.top_marker_px.get(slot.slot_id)
        if marker is None:
            return
        w, h = slot.screen_resolution
        if not (0 < marker[0] < w and 0 < marker[1] < h / 2):
            raise UnsafeCalibration("invalid top_marker_px for slot")
        mapping = homography(rectangle(slot.screen_resolution), quad)
        x, y = np.rint(project(mapping, [marker])[0]).astype(int)
        patch = frame.image[y - 1 : y + 2, x - 1 : x + 2]
        if patch.shape[:2] != (3, 3) or np.median(patch) >= 90:
            raise OrientationAnomaly(slot.slot_id, "expected top marker missing")

    def _match_slots(self, slots: list[Slot], candidates: list[Matrix]) -> list[tuple[int, int]]:
        old = np.array([s.calibration_points.physical_mm for s in slots])

        def layout(q: Matrix) -> Matrix:
            centers = q.mean(axis=1)
            widths = np.linalg.norm(q[:, 1] - q[:, 0], axis=1)
            return np.asarray((centers - centers.mean(axis=0)) / widths.mean(), np.float64)

        if len(slots) <= 4:
            if len(candidates) != len(slots):
                raise UnsafeCalibration("expected one screen per slot for bootstrap")
            expected = layout(old)

            def cost(order: tuple[int, ...]) -> float:
                return float(np.linalg.norm(layout(np.asarray(candidates)[list(order)]) - expected))

            orders = sorted(permutations(range(len(slots))), key=cost)
            if len(orders) > 1 and cost(orders[1]) - cost(orders[0]) < 0.2:
                raise UnsafeCalibration("ambiguous screen layout")
            return list(enumerate(orders[0]))

        if len(candidates) == len(slots):
            expected = layout(old)
            observed = layout(np.asarray(candidates))
            dists = np.linalg.norm(expected[:, None, :] - observed[None, :, :], axis=2)
            order = [int(np.argmin(row)) for row in dists]
            margins = [float(np.partition(row, 1)[1] - np.min(row)) for row in dists]
            if len(set(order)) != len(slots) or min(margins) < 0.2:
                raise UnsafeCalibration("ambiguous screen layout")
            return list(enumerate(order))

        if not (max(4, len(slots) - 2) <= len(candidates) < len(slots)):
            raise UnsafeCalibration("expected one screen per slot for bootstrap")

        # 个别空槽缺失时，用跨机柜远距槽位对的二维相似变换做稳健子集对齐。
        old_c = old.mean(axis=1)
        cand_c = np.array([q.mean(axis=0) for q in candidates], np.float64)
        best_pairs: list[tuple[int, int]] = []
        best_err = float("inf")
        n_slots = len(slots)
        n_cands = len(candidates)
        for a in range(n_slots):
            for b in range(a + 1, n_slots):
                dv = old_c[b] - old_c[a]
                old_d = float(np.linalg.norm(dv))
                if old_d < 150.0:
                    continue
                for p in range(n_cands):
                    for q in range(n_cands):
                        if p == q:
                            continue
                        cv_vec = cand_c[q] - cand_c[p]
                        cand_d = float(np.linalg.norm(cv_vec))
                        if cand_d < 50.0 or float(cv_vec @ dv) <= 0.0:
                            continue
                        cand_d2 = cand_d * cand_d
                        cos_s = float(cv_vec @ dv) / cand_d2
                        sin_s = float(cv_vec[0] * dv[1] - cv_vec[1] * dv[0]) / cand_d2
                        sim = np.array([[cos_s, sin_s], [-sin_s, cos_s]], np.float64)
                        mapped = (cand_c - cand_c[p]) @ sim + old_c[a]
                        dmat = np.linalg.norm(mapped[:, None, :] - old_c[None, :, :], axis=2)
                        assigned = [int(np.argmin(row)) for row in dmat]
                        row_mins = [float(dmat[j, assigned[j]]) for j in range(n_cands)]
                        if max(row_mins) <= 35.0 and len(set(assigned)) == n_cands:
                            total = sum(row_mins)
                            if total < best_err:
                                best_err = total
                                best_pairs = [(assigned[j], j) for j in range(n_cands)]
        if not best_pairs:
            raise UnsafeCalibration("expected one screen per slot for bootstrap")
        return sorted(best_pairs)

    def _fit_anchors(
        self, matched: list[tuple[Slot, Matrix]], bezel: float
    ) -> tuple[Matrix, float] | None:
        src_blocks = [quad for _, quad in matched]
        dst_blocks = [
            expand(np.asarray(slot.calibration_points.physical_mm), -bezel) for slot, _ in matched
        ]
        src = np.vstack(src_blocks)
        dst = np.vstack(dst_blocks)
        try:
            h = homography(src, dst)
        except ValueError:
            return None
        err = np.linalg.norm(project(h, src) - dst, axis=1)
        if float(np.max(err)) <= 1.0:
            return h, float(np.mean(err))
        if len(matched) < 4:
            return None
        # 启动前若个别槽位已碰歪，用 RANSAC 在多数正常锚点上建立刚性平面映射。
        h_raw, _ = cv2.findHomography(src, dst, cv2.RANSAC, 1.5)
        if h_raw is None or not np.isfinite(h_raw).all() or np.linalg.cond(h_raw) > 1e10:
            return None
        h0 = np.asarray(h_raw, np.float64)
        inliers = [
            idx
            for idx, (sb, db) in enumerate(zip(src_blocks, dst_blocks, strict=True))
            if float(np.max(np.linalg.norm(project(h0, sb) - db, axis=1))) <= 1.5
        ]
        if len(inliers) < max(3, (len(matched) + 1) // 2):
            return None
        in_src = np.vstack([src_blocks[idx] for idx in inliers])
        in_dst = np.vstack([dst_blocks[idx] for idx in inliers])
        try:
            h_in = homography(in_src, in_dst)
        except ValueError:
            return None
        in_err = np.linalg.norm(project(h_in, in_src) - in_dst, axis=1)
        if float(np.max(in_err)) <= 1.0:
            return h_in, float(np.mean(in_err))
        return None

    def _bootstrap(self, frame: CameraFrame, slots: list[Slot]) -> tuple[Matrix, float]:
        cfg = self.config
        anchors = [s for s in slots if not cfg.anchor_slots or s.slot_id in cfg.anchor_slots]
        if not anchors or not 1 <= len(slots) <= 16 or (len(slots) <= 4 and len(anchors) > 4):
            raise UnsafeCalibration("need 1-16 visible slots for bootstrap")
        if frame.z_down or any(self.watcher.occluded(frame, s) for s in slots):
            raise UnsafeCalibration("reference occluded")
        candidates: list[Matrix] = []
        partial: list[Matrix] = []
        for quads in screen_passes(frame.image):
            if len(quads) >= len(slots):
                candidates = quads
                break
            if len(slots) > 4 and not partial and max(4, len(slots) - 2) <= len(quads) < len(slots):
                partial = quads
        if not candidates:
            candidates = partial
        pairs = self._match_slots(slots, candidates)
        matched_anchors: list[tuple[Slot, Matrix]] = []
        for slot_idx, cand_idx in pairs:
            slot = slots[slot_idx]
            if slot in anchors:
                # 单个锚点也能拟合出错误的旋转或缩放，必须在拟合之前检查。
                _, aspect, yaw = metrics(candidates[cand_idx])
                self._upright(slot, aspect, yaw)
                self._check_marker(frame, slot, candidates[cand_idx])
                matched_anchors.append((slot, candidates[cand_idx]))
        if not matched_anchors:
            raise UnsafeCalibration("no visible anchor slots")
        bezel_options = [0.0] if cfg.bezel_mm == 0 else [0.0, cfg.bezel_mm]
        best: tuple[float, Matrix, float] | None = None
        for bz in bezel_options:
            fitted = self._fit_anchors(matched_anchors, bz)
            if fitted is not None:
                h, mean_err = fitted
                if best is None or mean_err < best[0]:
                    best = (mean_err, h, bz)
        if best is None:
            raise UnsafeCalibration("inconsistent anchors")
        return best[1], best[2]

    def _matches_any(
        self,
        frame: CameraFrame,
        visible: list[Slot],
        passes: Iterable[list[Matrix]],
        bezel_mm: float,
    ) -> bool:
        for slot in visible:
            for quads in passes:
                try:
                    cands = self._candidates(frame, slot, quads, bezel_mm=bezel_mm)
                except OrientationAnomaly:
                    break
                if len(cands) == 1:
                    return True
                if cands:
                    break
        return False

    def initialize(self, frame: CameraFrame, slots: list[Slot]) -> Matrix:
        if self.ready and self.img_to_mm is not None:
            return self.img_to_mm
        if self.img_to_mm is not None:
            if len(slots) < 2:
                self.ready = True
                return self.img_to_mm
            visible = [s for s in slots if not frame.z_down and not self.watcher.occluded(frame, s)]
            if not visible:
                return self.img_to_mm
            passes = CachedPasses(frame.image)
            bezel_options = [self.bezel_mm] if self.bezel_mm == 0 else [self.bezel_mm, 0.0]
            for bz in bezel_options:
                if self._matches_any(frame, visible, passes, bz):
                    self.bezel_mm = bz
                    self.ready = True
                    return self.img_to_mm
            # 静态参考点与当前多槽相机视野完全不匹配时，纯视觉重新标定平面单应矩阵。
            try:
                h, bz = self._bootstrap(frame, slots)
            except UnsafeCalibration:
                return self.img_to_mm
            self.img_to_mm = h
            self.bezel_mm = bz
            self.ready = True
            return h
        h, bz = self._bootstrap(frame, slots)
        self.img_to_mm = h
        self.bezel_mm = bz
        self.ready = True
        return h

    def validate(self, slot: Slot, points: Matrix) -> DriftResult:
        cfg = self.config
        old = np.asarray(slot.calibration_points.physical_mm)
        area0, aspect0, yaw0 = metrics(old)
        area, aspect, yaw = metrics(points)
        w, h = slot.screen_resolution
        if np.any(points < 0) or np.any(points > cfg.workspace_mm):
            raise UnsafeCalibration("outside workspace")
        # 先检查面积是否符合真实屏幕，避免横向透光槽或局部 UI 卡片误触发 OrientationAnomaly。
        if abs(area / area0 - 1) > cfg.area_tolerance:
            raise UnsafeCalibration("area or aspect ratio changed")
        self._upright(slot, aspect, yaw)
        self._upright(slot, aspect0, yaw0)
        if (
            abs(aspect / aspect0 - 1) > cfg.aspect_tolerance
            or abs(aspect / (w / h) - 1) > cfg.aspect_tolerance
            or abs(aspect0 / (w / h) - 1) > cfg.aspect_tolerance
        ):
            raise UnsafeCalibration("area or aspect ratio changed")
        shift = float(np.linalg.norm(points.mean(axis=0) - old.mean(axis=0)))
        delta = yaw - yaw0
        if shift > 0.45 * np.linalg.norm(old[1] - old[0]):
            raise UnsafeCalibration("uncertain slot identity")
        calibration = CalibrationPoints(
            pixel=rectangle(slot.screen_resolution), physical_mm=points.tolist()
        )
        drift = (
            shift > cfg.center_limit_mm
            or abs(delta) > cfg.angle_limit_deg
            or self.misses.get(slot.slot_id, 0) >= cfg.miss_limit
        )
        return DriftResult(calibration, shift, delta, drift)

    def measure(
        self, frame: CameraFrame, slot: Slot, *, passes: Iterable[list[Matrix]] | None = None
    ) -> DriftResult:
        if self.img_to_mm is None or frame.z_down or self.watcher.occluded(frame, slot):
            raise UnsafeCalibration("unmapped or occluded screen")
        for quads in screen_passes(frame.image) if passes is None else passes:
            candidates = self._candidates(frame, slot, quads)
            if len(candidates) == 1:
                return candidates[0]
            if candidates:
                break
        raise UnsafeCalibration("expected one plausible screen")

    def _candidates(
        self,
        frame: CameraFrame,
        slot: Slot,
        quads: list[Matrix],
        bezel_mm: float | None = None,
    ) -> list[DriftResult]:
        assert self.img_to_mm is not None
        bz = self.bezel_mm if bezel_mm is None else bezel_mm
        old = np.asarray(slot.calibration_points.physical_mm)
        area0, _, _ = metrics(old)
        center = old.mean(axis=0)
        radius = 0.45 * np.linalg.norm(old[1] - old[0])
        scored: list[tuple[float, float, Matrix, DriftResult]] = []
        for quad in quads:
            points = expand(project(self.img_to_mm, quad), bz)
            # 先按位置归槽，不能因邻槽横放而隔离当前手机。
            if np.linalg.norm(points.mean(axis=0) - center) > radius:
                continue
            try:
                # 原始亮区和刚体拟合都必须过安检。
                self.validate(slot, points)
                self._check_marker(frame, slot, quad)
                fitted = fit_rigid(old, points)
                if np.max(np.linalg.norm(points - fitted, axis=1)) <= 2.5:
                    area_p = cv2.contourArea(points.astype(np.float32))
                    res = self.validate(slot, fitted)
                    scored.append((abs(area_p / area0 - 1), res.center_shift_mm, points, res))
            except OrientationAnomaly:
                raise
            except UnsafeCalibration:
                continue
        if len(scored) > 1:
            centers = [pts.mean(axis=0) for _, _, pts, _ in scored]
            if all(
                float(np.linalg.norm(a - b)) < 3.0
                for i, a in enumerate(centers)
                for b in centers[i + 1 :]
            ):
                scored.sort(key=lambda item: (item[0], item[1]))
                return [scored[0][3]]
        return [item[3] for item in scored]

    async def apply(self, gw: GatewayClient, trace: str, slot: Slot, result: DriftResult) -> Slot:
        checked = self.validate(slot, np.asarray(result.calibration.physical_mm))
        updated = await gw.patch(trace, slot.slot_id, checked.calibration)
        if (
            updated.slot_id != slot.slot_id
            or updated.screen_resolution != slot.screen_resolution
            or updated.calibration_points != checked.calibration
        ):
            raise UnsafeCalibration("gateway calibration mismatch")
        self.misses[slot.slot_id] = 0
        return updated
