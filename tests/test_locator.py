import time

import cv2
import numpy as np
import pytest

from weaver.vision.locator import RingLocator, TemplateLocator


@pytest.mark.parametrize("locator", [RingLocator(), TemplateLocator()])
@pytest.mark.parametrize("radius", [34, 40])
async def test_ring(locator, radius):
    im = np.full((400, 300, 3), 255, np.uint8)
    assert not (await locator.locate(im)).elements
    cv2.circle(im, (120, 230), radius, (187, 166, 143), 2)
    result = await locator.locate(im)
    assert result.elapsed_ms > 0
    assert result.elements[0].center == pytest.approx((120, 230), abs=3)
    with pytest.raises(ValueError):
        await locator.locate(im[:30])
    with pytest.raises(ValueError):
        await locator.locate(im, timeout_s=0)


async def test_bounds_timeout_and_failure():
    im = np.zeros((200, 200, 3), np.uint8)
    locator = TemplateLocator()
    locator.detect = lambda _: [-1, 0, 80, 80]
    with pytest.raises(ValueError):
        await locator.locate(im)
    locator.detect = lambda _: time.sleep(0.04)
    with pytest.raises(TimeoutError):
        await locator.locate(im, timeout_s=0.002)
    locator.detect = lambda _: 1 / 0
    with pytest.raises(ZeroDivisionError):
        await locator.locate(im)
