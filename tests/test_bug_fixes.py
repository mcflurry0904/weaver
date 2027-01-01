"""Regression tests for Bugs 1, 2, and 3A."""

import numpy as np
from test_macros import cabinet as cabinet
from test_macros import tick
from test_runner_e2e_mock import rack as rack

from weaver.clients.camera import now_ms
from weaver.config import load_config
from weaver.macros.models import MacroGoal
from weaver.models import CalibrationPoints, CameraFrame, ScreenObservation, Slot
from weaver.policies.web_mock_feed import FeedPolicy
from weaver.vision.analyzer import ScreenAnalyzer, find_cards, hand_projection
from weaver.vision.calibrator import DriftCalibrator, UnsafeCalibration


def _make_colorful_feed(scroll_px: int = 0) -> np.ndarray:
    """Create a 360x800 colorful social-feed image with 4 distinct bands."""
    img = np.full((800, 360, 3), (242, 240, 238), dtype=np.uint8)
    colors = [
        (220, 140, 40),
        (60, 180, 90),
        (190, 70, 210),
        (45, 110, 235),
        (160, 195, 50),
        (230, 80, 110),
    ]
    for i, bgr in enumerate(colors):
        y0 = 96 + i * 190 - scroll_px
        y1 = y0 + 165
        if y1 <= 80 or y0 >= 730:
            continue
        cy0, cy1 = max(80, y0), min(730, y1)
        img[cy0:cy1, 18:342] = (255, 255, 255)
        ay0, ay1 = max(80, y0 + 48), min(730, y0 + 130)
        if ay1 > ay0:
            img[ay0:ay1, 30:330] = bgr
            # Add internal texture for template matching uniqueness
            img[ay0 + 8 : min(ay1, ay0 + 28), 44 + (i * 29) % 160 : 124 + (i * 29) % 160] = (
                255 - bgr[0],
                255 - bgr[1],
                255 - bgr[2],
            )
    return img


def test_colorful_feed_detect_and_verify_scroll():
    slot = Slot(
        slot_id="phone_01",
        screen_resolution=(1080, 2400),
        calibration_points=CalibrationPoints(
            pixel=[[0, 0], [1080, 0], [1080, 2400], [0, 2400]],
            physical_mm=[[20, 20], [92, 20], [92, 180], [20, 180]],
        ),
        safe_margin_mm=2.0,
    )
    img0 = _make_colorful_feed(0)
    img1 = _make_colorful_feed(120)
    cards0 = find_cards(img0)
    cards1 = find_cards(img1)
    assert len(cards0) >= 2 and len(cards1) >= 2
    obs0 = ScreenObservation(img0, 100, None, cards0)
    obs1 = ScreenObservation(img1, 200, None, cards1)
    policy = FeedPolicy(seed=1)
    assert policy.decide(obs0, slot) is not None
    assert policy.verify(obs0, obs1)
    assert not policy.verify(obs0, obs0)


def test_colorful_screen_calibration_and_occlusion():
    slot = Slot(
        slot_id="phone_01",
        screen_resolution=(1080, 2400),
        calibration_points=CalibrationPoints(
            pixel=[[0, 0], [1080, 0], [1080, 2400], [0, 2400]],
            physical_mm=[[20, 20], [92, 20], [92, 180], [20, 180]],
        ),
        safe_margin_mm=2.0,
    )
    cfg = load_config(preset="virtual").model_copy(
        update={
            "references": CalibrationPoints(
                pixel=[[0, 0], [400, 0], [400, 400], [0, 400]],
                physical_mm=[[0, 0], [400, 0], [400, 400], [0, 400]],
            )
        }
    )
    cal = DriftCalibrator(cfg)
    cal.ready = True
    img = np.full((400, 400, 3), 25, dtype=np.uint8)
    img[20:180, 20:92] = (180, 90, 40)  # saturated colorful screen
    res = cal.measure(CameraFrame(img, 100, 1, (0, 0), False), slot)
    assert not res.drifted
    # Occluded screen with large dark hole fails closed
    occ = img.copy()
    occ[60:140, 30:82] = 0
    try:
        cal.measure(CameraFrame(occ, 100, 2, (0, 0), False), slot)
    except UnsafeCalibration:
        pass
    else:
        raise AssertionError("Expected UnsafeCalibration on occluded colorful screen")


def test_hand_projection_covers_full_screen_without_clipping():
    cfg = load_config(preset="virtual")
    assert cfg.hand is not None
    analyzer = ScreenAnalyzer(cfg)
    # Test representative stations including top-row tall phone_02 (worst case)
    stations = [
        ("phone_01", (4.0, 24.4), (75.5, 174.0), (1206, 2622)),
        ("phone_02", (5.9, 12.1), (82.4, 180.1), (1080, 2400)),
        ("phone_05", (4.0, 237.7), (75.2, 390.0), (1200, 2670)),
        ("phone_08", (315.9, 236.1), (392.4, 400.0), (1080, 2400)),
    ]
    for slot_id, (x0, y0), (x1, y1), res in stations:
        slot = Slot(
            slot_id=slot_id,
            screen_resolution=res,
            calibration_points=CalibrationPoints(
                pixel=[[0, 0], [res[0], 0], [res[0], res[1]], [0, res[1]]],
                physical_mm=[[x0, y0], [x1, y0], [x1, y1], [x0, y1]],
            ),
            safe_margin_mm=2.0,
        )
        hover = analyzer.hover(slot)
        assert 0.0 <= hover[0] <= 400.0 and 0.0 <= hover[1] <= 400.0
        frame = CameraFrame(np.zeros((540, 960, 3), dtype=np.uint8), 100, 1, hover, False)
        pts = hand_projection(frame, slot, cfg.hand)
        assert np.all(pts[:, 0] >= 20.0) and np.all(pts[:, 0] <= 940.0), (slot_id, pts)
        assert np.all(pts[:, 1] >= 20.0) and np.all(pts[:, 1] <= 520.0), (slot_id, pts)


async def test_consecutive_manual_macros_ignore_patrol_cooldown(cabinet, rack):
    rt, m, s = cabinet
    rt.cfg.scheduler.burst_min = rt.cfg.scheduler.burst_max = 4
    s.cooldown_until_ms = now_ms() + 60_000
    r1 = await m.enqueue(s, MacroGoal(skill="target_burst"), "autonomous")
    r2 = await m.enqueue(s, MacroGoal(skill="target_burst"), "autonomous")
    for _ in range(len(r1.steps) + len(r2.steps)):
        await tick(rt)
    assert r1.status == "COMPLETED"
    assert r2.status == "COMPLETED"
    assert s.cooldown_until_ms == 0
