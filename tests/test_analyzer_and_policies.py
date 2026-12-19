import cv2
import numpy as np
import pytest

from weaver.config import WeaverConfig, load_config
from weaver.models import CameraFrame
from weaver.policies.web_mock_feed import FeedPolicy
from weaver.policies.web_mock_target import TargetPolicy
from weaver.vision.analyzer import ScreenAnalyzer, hand_projection
from weaver.vision.fallback import NullProvider
from weaver.vision.geometry import homography, rectangle


def grid(center=(180, 400), taps=0, inline=False):
    im = np.full((800, 360, 3), 255, np.uint8)
    for x in [120, 240]:
        cv2.line(im, (x, 0), (x, 799), (236, 228, 220), 2)
    for y in range(160, 800, 160):
        cv2.line(im, (0, y), (359, y), (236, 228, 220), 2)
    cv2.circle(im, center, 40, (187, 166, 143), 2)
    cv2.drawMarker(im, center, (187, 166, 143), cv2.MARKER_CROSS, 102, 2)
    label = (108, 35) if inline else (256, 61)
    digit = (150, 35) if inline else (321, 61)
    cv2.putText(im, "taps", label, cv2.FONT_HERSHEY_SIMPLEX, 0.48, (139, 114, 97), 1, cv2.LINE_AA)
    cv2.putText(im, str(taps), digit, cv2.FONT_HERSHEY_SIMPLEX, 0.5, (100, 80, 70), 2, cv2.LINE_AA)
    return im


def feed(offset):
    image = np.full((800, 360, 3), 255, np.uint8)
    for i in range(7):
        y = 76 + 140 * i - offset % 140
        cv2.rectangle(image, (24, y), (336, y + 120), (252, 249, 247), -1)
        cv2.putText(
            image, f"Feed Card #{i}", (42, y + 36), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (85, 65, 51), 2
        )
    image[:69] = 255
    return image


def frame(img):
    return CameraFrame(img, 1, 123, (56, 122), False)


async def test_target(slot):
    analyzer = ScreenAnalyzer(WeaverConfig())
    policy = TargetPolicy()
    image = grid((162, 419))
    before = policy.observe(analyzer, frame(image), slot)
    assert np.allclose(policy.decide(before, slot).pixel_xy, (486, 1257), atol=6)
    cv2.circle(image, (250, 415), 10, (38, 38, 220), -1)
    assert not policy.verify(before, analyzer.analyze(frame(image), slot))
    cv2.circle(image, (162, 419), 15, (35, 40, 171), -1)
    assert not policy.verify(before, analyzer.analyze(frame(image), slot))
    cv2.circle(image, (162, 419), 10, (38, 38, 220), -1)
    assert not policy.verify(before, analyzer.analyze(frame(image), slot))
    assert await NullProvider().suggest(before) is None
    assert FeedPolicy().decide(before, slot) is None


@pytest.mark.parametrize("inline", [False, True])
def test_counter_only_after_lift(slot, inline):
    analyzer = ScreenAnalyzer(WeaverConfig())
    policy = TargetPolicy()
    before = analyzer.analyze(frame(grid(taps=0, inline=inline)), slot)
    assert policy.decide(before, slot).dwell_ms == 80
    assert not policy.verify(before, before)
    changed = grid(taps=1, inline=inline)
    result = policy.verify(before, analyzer.analyze(frame(changed), slot))
    assert result.hit and result.signal == "tap_counter" and result.changed_pixels >= 8
    changed[:70] = 255
    assert not policy.verify(before, analyzer.analyze(frame(changed), slot))
    assert not policy.verify(before, analyzer.analyze(frame(grid((152, 420), 1, inline)), slot))


def test_pale_ring(slot):
    image = np.full((800, 360, 3), 255, np.uint8)
    cv2.circle(image, (180, 400), 48, (225, 213, 203), 2)
    obs = ScreenAnalyzer(WeaverConfig()).analyze(frame(image), slot)
    assert np.allclose(obs.target, (180, 400), atol=2)


def test_feed(slot):
    analyzer = ScreenAnalyzer(WeaverConfig())
    policy = FeedPolicy()
    before = policy.observe(analyzer, frame(feed(0)), slot)
    assert TargetPolicy().decide(before, slot) is None
    assert policy.decide(before, slot).end_px[1] == 840
    assert policy.decide(before, slot).duration_ms is None
    assert not policy.verify(before, before)
    assert policy.verify(before, analyzer.analyze(frame(feed(240)), slot))


def test_mount(slot):
    cfg = load_config(preset="virtual")
    f = CameraFrame(np.zeros((540, 960, 3), np.uint8), 1, 123, (81, 62), False)
    corners = hand_projection(f, slot, cfg.hand)
    f.image[:] = cv2.warpPerspective(grid(), homography(rectangle((360, 800)), corners), (960, 540))
    analyzer = ScreenAnalyzer(cfg)
    assert analyzer.hover(slot) == (81, 62)
    assert np.allclose(analyzer.analyze(f, slot).target, (180, 400), atol=2)
    with pytest.raises(ValueError):
        ScreenAnalyzer(WeaverConfig()).analyze(frame(np.zeros_like(f.image)), slot)
