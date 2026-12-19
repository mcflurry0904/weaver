import cv2
import numpy as np
from numpy.typing import ArrayLike, NDArray

from ..models import Image, Quad, Size

Matrix = NDArray[np.float64]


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
    return np.asarray(cv2.warpPerspective(image, h, size), np.uint8)


def ordered(corners: ArrayLike) -> Matrix:
    pts = np.asarray(corners, np.float64).reshape(4, 2)
    x, y = (pts - pts.mean(axis=0)).T
    pts = pts[np.argsort(np.arctan2(y, x))]
    return np.asarray(np.roll(pts, -int(np.argmin(pts.sum(axis=1))), axis=0), np.float64)
