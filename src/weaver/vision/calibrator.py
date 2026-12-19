import math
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


def screens(image: Image) -> list[Matrix]:
    mask = cv2.inRange(image, (215, 215, 215), (255, 255, 255))
    # 闭运算可能跨过窄边框，将手机与白色底板粘连。
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    return _outlines(np.asarray(closed, np.uint8)) or _outlines(np.asarray(mask, np.uint8))


def _outlines(mask: Image) -> list[Matrix]:
    contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)
    result = []
    for c in contours:
        area = cv2.contourArea(c)
        if area < 600 or area < 0.96 * cv2.contourArea(cv2.convexHull(c)):
            continue
        x, y, w, h = cv2.boundingRect(c)
        if min(x, y) <= 0 or x + w >= mask.shape[1] or y + h >= mask.shape[0]:
            continue
        poly = cv2.approxPolyDP(c, 0.025 * cv2.arcLength(c, True), True)
        if len(poly) != 4 or not cv2.isContourConvex(poly):
            continue
        try:
            quad = edge_fit(c.reshape(-1, 2).astype(np.float64), ordered(poly))
        except UnsafeCalibration:
            continue
        interior = np.zeros((h, w), np.uint8)
        cv2.drawContours(interior, [c], -1, 255, -1, offset=(-x, -y))
        if cv2.mean(mask[y : y + h, x : x + w], mask=interior)[0] < 0.9 * 255:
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
        self.misses: dict[str, int] = {}

    def record_tap(self, key: str, hit: bool) -> bool:
        self.misses[key] = 0 if hit else self.misses.get(key, 0) + 1
        return self.misses[key] >= self.config.miss_limit

    def initialize(self, frame: CameraFrame, slots: list[Slot]) -> Matrix:
        if self.img_to_mm is not None:
            return self.img_to_mm
        cfg = self.config
        anchors = [s for s in slots if not cfg.anchor_slots or s.slot_id in cfg.anchor_slots]
        candidates = screens(frame.image)
        if not 1 <= len(anchors) <= 4 or len(candidates) != len(slots) or len(slots) > 4:
            raise UnsafeCalibration("need 1-4 visible slots for bootstrap")
        if any(self.watcher.occluded(frame, s) for s in slots):
            raise UnsafeCalibration("reference occluded")
        # The overhead view is upright. Match all screens by relative layout, fit only trusted ones.
        old = np.array([s.calibration_points.physical_mm for s in slots])

        def layout(q: Matrix) -> Matrix:
            centers = q.mean(axis=1)
            widths = np.linalg.norm(q[:, 1] - q[:, 0], axis=1)
            return np.asarray((centers - centers.mean(axis=0)) / widths.mean(), np.float64)

        expected = layout(old)

        def cost(order: tuple[int, ...]) -> float:
            return float(np.linalg.norm(layout(np.asarray(candidates)[list(order)]) - expected))

        orders = sorted(permutations(range(len(slots))), key=cost)
        if len(orders) > 1 and cost(orders[1]) - cost(orders[0]) < 0.2:
            raise UnsafeCalibration("ambiguous screen layout")
        src: list[Matrix] = []
        dst: list[Matrix] = []
        for i, j in enumerate(orders[0]):
            if slots[i] in anchors:
                src.extend(candidates[j])
                dst.extend(expand(old[i], -cfg.bezel_mm))
        h = homography(src, dst)
        if np.max(np.linalg.norm(project(h, src) - dst, axis=1)) > 1:
            raise UnsafeCalibration("inconsistent anchors")
        self.img_to_mm = h
        return h

    def validate(self, slot: Slot, points: Matrix) -> DriftResult:
        cfg = self.config
        old = np.asarray(slot.calibration_points.physical_mm)
        area0, aspect0, yaw0 = metrics(old)
        area, aspect, yaw = metrics(points)
        if np.any(points < 0) or np.any(points > cfg.workspace_mm):
            raise UnsafeCalibration("outside workspace")
        if (
            abs(area / area0 - 1) > cfg.area_tolerance
            or abs(aspect / aspect0 - 1) > cfg.aspect_tolerance
        ):
            raise UnsafeCalibration("area or aspect ratio changed")
        shift = float(np.linalg.norm(points.mean(axis=0) - old.mean(axis=0)))
        delta = (yaw - yaw0 + 180) % 360 - 180
        if (
            shift > 0.45 * min(np.linalg.norm(old[1] - old[0]), np.linalg.norm(old[2] - old[1]))
            or abs(delta) > 25
        ):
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

    def measure(self, frame: CameraFrame, slot: Slot) -> DriftResult:
        if self.img_to_mm is None or frame.z_down or self.watcher.occluded(frame, slot):
            raise UnsafeCalibration("unmapped or occluded screen")
        candidates = self._candidates(slot, screens(frame.image))
        if not candidates:
            # 强反光时亮色底板与斜边可能相连。只在没有可用匹配时分离更亮的屏幕。
            bright = cv2.inRange(frame.image, (245, 245, 245), (255, 255, 255))
            candidates = self._candidates(slot, _outlines(np.asarray(bright, np.uint8)))
        if len(candidates) != 1:
            raise UnsafeCalibration("expected one plausible screen")
        return candidates[0]

    def _candidates(self, slot: Slot, quads: list[Matrix]) -> list[DriftResult]:
        assert self.img_to_mm is not None
        candidates = []
        for quad in quads:
            points = expand(project(self.img_to_mm, quad), self.config.bezel_mm)
            try:
                # Validate the raw outline first. A fit must never conceal a bad detection.
                self.validate(slot, points)
                fitted = fit_rigid(np.asarray(slot.calibration_points.physical_mm), points)
                if np.max(np.linalg.norm(points - fitted, axis=1)) <= 2.5:
                    candidates.append(self.validate(slot, fitted))
            except UnsafeCalibration:
                continue
        return candidates

    async def apply(self, gw: GatewayClient, trace: str, slot: Slot, result: DriftResult) -> Slot:
        checked = self.validate(slot, np.asarray(result.calibration.physical_mm))
        updated = await gw.patch(trace, slot.slot_id, checked.calibration)
        if updated.slot_id != slot.slot_id or updated.calibration_points != checked.calibration:
            raise UnsafeCalibration("gateway calibration mismatch")
        self.misses[slot.slot_id] = 0
        return updated
