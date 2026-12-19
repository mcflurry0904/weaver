"""定位规范尺度下的圆靶，返回图中包围框。"""

import cv2
import numpy as np
from numpy.typing import NDArray


def square(x: float, y: float) -> list[float]:
    return [float(v) for v in (x - 40, y - 40, x + 40, y + 40)]


def hough(image: NDArray[np.uint8]) -> list[float] | None:
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    circles = cv2.HoughCircles(
        gray, cv2.HOUGH_GRADIENT, 1.2, 60, param1=35, param2=34, minRadius=36, maxRadius=44
    )
    return None if circles is None else square(*circles[0, 0, :2])


def template(image: NDArray[np.uint8]) -> list[float] | None:
    edges = cv2.Canny(image, 12, 30)
    kernel = np.zeros((101, 101), np.uint8)
    cv2.circle(kernel, (50, 50), 40, 255, 5)
    scores = cv2.matchTemplate(edges, kernel, cv2.TM_CCORR_NORMED)
    _, score, _, (x, y) = cv2.minMaxLoc(scores)
    return square(x + 50, y + 50) if score >= 0.24 else None
