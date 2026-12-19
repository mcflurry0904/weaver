"""只处理图像。不把像素位置当作物理坐标。"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from time import perf_counter
from typing import Protocol

import numpy as np

from ..models import Image, Point
from .rings import hough, template


@dataclass(frozen=True)
class DetectedElement:
    label: str
    box: tuple[float, float, float, float]

    @property
    def center(self) -> Point:
        x, y, r, b = self.box
        return (x + r) / 2, (y + b) / 2


@dataclass(frozen=True)
class LocateResult:
    elements: tuple[DetectedElement, ...]
    elapsed_ms: float


class VisionLocator(Protocol):
    async def locate(self, image: Image, *, timeout_s: float = 1) -> LocateResult: ...


class RingLocator:
    detect: Callable[[Image], list[float] | None] = staticmethod(hough)

    async def locate(self, image: Image, *, timeout_s: float = 1) -> LocateResult:
        if (
            image.ndim != 3
            or image.shape[2] != 3
            or min(image.shape[:2]) < 101
            or image.dtype != np.uint8
        ):
            raise ValueError("需要至少 101×101 的 BGR 图")
        if not 0 < timeout_s <= 60:
            raise ValueError("超时须在 0 至 60 秒内")
        start = perf_counter()
        async with asyncio.timeout(timeout_s):
            box = await asyncio.to_thread(self.detect, image.copy())
        elements: tuple[DetectedElement, ...] = ()
        if box is not None:
            x, y, r, b = box
            if not (0 <= x < r <= image.shape[1] and 0 <= y < b <= image.shape[0]):
                raise ValueError("目标框超出图像")
            elements = (DetectedElement("ring", (x, y, r, b)),)
        return LocateResult(elements, (perf_counter() - start) * 1000)


class TemplateLocator(RingLocator):
    detect = staticmethod(template)
