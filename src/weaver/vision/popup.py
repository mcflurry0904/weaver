"""通用弹窗关闭键检测（白色叉号的橙色方形关闭键）。"""

import cv2
import numpy as np

from ..models import Image, Point


def close_button(image: Image) -> Point | None:
    """只认白色叉号的橙色方形关闭键。多个候选时拒绝点击。"""
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (5, 135, 135), (25, 255, 255))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    found = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if not (
            32 <= w <= 68
            and 32 <= h <= 68
            and abs(w - h) < 8
            and 18 < x < image.shape[1] - w - 18
            and 70 < y < image.shape[0] - h - 18
        ):
            continue
        roi = cv2.resize(image[y : y + h, x : x + w], (40, 40))
        white = np.all(roi > 185, axis=2)
        if (
            all(np.mean(np.diag(a)[10:30]) > 0.60 for a in (white, white[:, ::-1]))
            and mask[y : y + h, x : x + w].mean() > 130
        ):
            found.append((x + w / 2, y + h / 2))
    return found[0] if len(found) == 1 else None
