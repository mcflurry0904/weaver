import cv2
import numpy as np
import pytest

from weaver.vision.geometry import homography, ordered, project, rectangle, rectify


def test_warp():
    corners = np.array([[55, 34], [310, 20], [350, 350], [30, 380]])
    assert np.allclose(ordered(corners[[1, 3, 2, 0]]), corners)
    h = homography(rectangle((100, 200)), corners)
    sample = [(23, 65), (56, 124), (90, 178)]
    assert np.allclose(project(np.linalg.inv(h), project(h, sample)), sample)
    image = np.zeros((400, 400, 3), np.uint8)
    cv2.circle(
        image, tuple(np.rint(project(h, [(50, 100)])[0]).astype(int)), 16, (255, 255, 255), -1
    )
    rect = rectify(image, corners, (100, 200))
    assert np.allclose(np.argwhere(rect[:, :, 0] > 127).mean(axis=0), (100, 50), atol=0.5)


def test_degenerate():
    with pytest.raises(ValueError):
        homography([(1, 2)] * 4, rectangle((5, 10)))
    with pytest.raises(ValueError):
        homography([], [])
    with pytest.raises(ValueError):
        project(np.zeros((3, 3)), [(10, 20)])
