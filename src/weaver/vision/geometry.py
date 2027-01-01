import cv2
import numpy as np
from numpy.typing import ArrayLike, NDArray

from ..models import Image, Quad, Size, Slot, Swipe, Tap

Matrix = NDArray[np.float64]


def canvas_size(size: Size, width: int) -> Size:
    return width, round(width * size[1] / size[0])


def check_touch(slot: Slot, intent: Tap | Swipe) -> None:
    """检查点击或滑动两端到该槽有效显示区边缘的毫米距离。"""
    cal = slot.calibration_points
    if intent.phone_id != slot.slot_id or cal.pixel != rectangle(slot.screen_resolution):
        raise ValueError("slot or pixel calibration mismatch")
    points = [intent.pixel_xy] if isinstance(intent, Tap) else [intent.start_px, intent.end_px]
    outline = np.asarray(cal.physical_mm, np.float32)
    for x, y in project(homography(cal.pixel, cal.physical_mm), points):
        if cv2.pointPolygonTest(outline, (float(x), float(y)), True) < slot.safe_margin_mm:
            raise ValueError("outside slot safe margin")


def rectangle(size: Size) -> Quad:
    w, h = size
    return ((0, 0), (w, 0), (w, h), (0, h))


def homography(source: ArrayLike, target: ArrayLike) -> Matrix:
    src, dst = np.asarray(source, np.float64), np.asarray(target, np.float64)
    if (
        src.shape != dst.shape
        or src.ndim != 2
        or src.shape[1] != 2
        or len(src) < 4
        or not np.isfinite([src, dst]).all()
    ):
        raise ValueError("expected matching finite 2D points")
    h, _ = cv2.findHomography(src, dst, 0)
    if h is None or not np.isfinite(h).all() or np.linalg.cond(h) > 1e10:
        raise ValueError("singular homography")
    return np.asarray(h, np.float64)


def project(h: Matrix, points: ArrayLike) -> Matrix:
    pts = np.asarray(points, np.float64).reshape(-1, 2)
    result = np.column_stack((pts, np.ones(len(pts)))) @ h.T
    if not np.isfinite(result).all() or np.any(abs(result[:, 2]) < 1e-10):
        raise ValueError("invalid projection")
    return np.asarray(result[:, :2] / result[:, 2:], np.float64)


def rectify(image: Image, corners: ArrayLike, size: Size) -> Image:
    h = homography(corners, rectangle(size))
    return np.asarray(cv2.warpPerspective(image, h, size, flags=cv2.INTER_CUBIC), np.uint8)


def ordered(corners: ArrayLike) -> Matrix:
    """按图像上下两行分组，分别从左到右、从右到左取点。"""
    pts = np.asarray(corners, np.float64).reshape(4, 2)
    rows = pts[np.lexsort((pts[:, 0], pts[:, 1]))]
    top, bottom = rows[:2], rows[2:]
    return np.vstack((top[np.argsort(top[:, 0])], bottom[np.argsort(-bottom[:, 0])]))
