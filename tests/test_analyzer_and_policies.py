import cv2
import numpy as np
import pytest

from weaver.config import HandMount, WeaverConfig, load_config
from weaver.models import CalibrationPoints, CameraFrame, Slot
from weaver.policies.web_mock_feed import FeedPolicy
from weaver.policies.web_mock_target import TargetPolicy
from weaver.vision.analyzer import ScreenAnalyzer, find_target, hand_projection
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
    assert policy.decide(before, slot).start_px == (648.0, 1512.0)
    assert policy.decide(before, slot).end_px == (648.0, 888.0)
    assert policy.decide(before, slot).duration_ms is None
    assert not policy.verify(before, before)
    assert policy.verify(before, analyzer.analyze(frame(feed(240)), slot))


def test_mount(slot):
    cfg = load_config(preset="virtual")
    analyzer = ScreenAnalyzer(cfg)
    hover = analyzer.hover(slot)
    assert hover == (56 + cfg.hand.hover_dx_mm, 100 + cfg.hand.hover_dy_mm)
    f = CameraFrame(np.zeros((540, 960, 3), np.uint8), 1, 123, hover, False)
    corners = hand_projection(f, slot, cfg.hand)
    f.image[:] = cv2.warpPerspective(grid(), homography(rectangle((360, 800)), corners), (960, 540))
    assert np.allclose(analyzer.analyze(f, slot).target, (180, 400), atol=2)
    with pytest.raises(ValueError):
        ScreenAnalyzer(WeaverConfig()).analyze(frame(np.zeros_like(f.image)), slot)


def test_hand_projection_nonzero_target_z():
    mount = HandMount(
        offset_mm=(0.0, 45.20386416120654, 78.0),
        fov_deg=60.0,
        plane_z_mm=13.0,
        target_z_mm=13.0,
    )
    center_slot = Slot(
        slot_id="center",
        screen_resolution=(720, 1600),
        safe_margin_mm=2.0,
        calibration_points=CalibrationPoints(
            pixel=rectangle((720, 1600)),
            physical_mm=((100.0, 100.0), (140.0, 100.0), (140.0, 140.0), (100.0, 140.0)),
        ),
    )
    f = CameraFrame(np.zeros((540, 960, 3), np.uint8), 1, 1, (120.0, 120.0), False)
    pts = hand_projection(f, center_slot, mount)
    # 光轴瞄准 (gantry_x, gantry_y, target_z_mm=13.0)，正对 (120, 120) 的对称四角中心应投影到 (480, 270)
    # 同时与 target_z_mm=0.0 的旧投影明显不同。
    zero_mount = mount.model_copy(update={"target_z_mm": 0.0})
    pts_zero = hand_projection(f, center_slot, zero_mount)
    assert np.allclose(pts[0, 0] + pts[1, 0], 960.0, atol=1e-6)
    assert np.allclose(pts[2, 0] + pts[3, 0], 960.0, atol=1e-6)
    assert abs(pts[:, 1].mean() - 270.0) < abs(pts_zero[:, 1].mean() - 270.0)
    # 单点直接置于 (gantry_x, gantry_y, target_z_mm) 时投影严格等于 (w/2, h/2)。
    pin = center_slot.model_copy(
        update={
            "calibration_points": CalibrationPoints(
                pixel=rectangle((720, 1600)),
                physical_mm=((120.0, 120.0), (121.0, 120.0), (121.0, 121.0), (120.0, 121.0)),
            )
        }
    )
    assert np.allclose(hand_projection(f, pin, mount)[0], (480.0, 270.0), atol=1e-6)


def test_scaled_420_to_360_target_and_counter(slot):
    def render_420(taps: int) -> np.ndarray:
        cw, ch = 420, 933
        im = np.full((ch, cw, 3), 255, np.uint8)
        for i in range(1, 3):
            cv2.line(im, (round(cw * i / 3), 0), (round(cw * i / 3), ch - 1), (236, 228, 220), 2)
        for j in range(1, 5):
            cv2.line(im, (0, round(ch * j / 5)), (cw - 1, round(ch * j / 5)), (236, 228, 220), 2)
        cx, cy = cw // 2, ch // 2
        cv2.circle(im, (cx, cy), 40, (187, 166, 143), 2, cv2.LINE_AA)
        cv2.line(im, (cx - 51, cy), (cx + 51, cy), (187, 166, 143), 2)
        cv2.line(im, (cx, cy - 51), (cx, cy + 51), (187, 166, 143), 2)
        im[:84] = 255
        txt = f"taps {taps}"
        (tw, _), _ = cv2.getTextSize(txt, cv2.FONT_HERSHEY_SIMPLEX, 0.52, 1)
        cv2.putText(
            im, txt, (cw - 26 - tw, 77), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (139, 114, 97), 1, cv2.LINE_AA
        )
        return cv2.resize(im, (360, 800), interpolation=cv2.INTER_LINEAR)

    im0, im1, im9, im10 = (render_420(n) for n in (0, 1, 9, 10))
    assert np.allclose(find_target(im0), (180.0, 400.0), atol=3.0)
    analyzer = ScreenAnalyzer(WeaverConfig())
    policy = TargetPolicy()
    obs0, obs1, obs9, obs10 = (analyzer.analyze(frame(im), slot) for im in (im0, im1, im9, im10))
    assert policy.verify(obs0, obs1).hit
    assert policy.verify(obs9, obs10).hit


@pytest.mark.parametrize("res", [(720, 1600), (720, 1280)])
def test_feed_420_canvas_non_resonant_and_fold_fallback(res):
    s = Slot(
        slot_id="phone_02",
        screen_resolution=res,
        safe_margin_mm=2.0,
        calibration_points=CalibrationPoints(
            pixel=rectangle(res), physical_mm=((20, 20), (92, 20), (92, 180), (20, 180))
        ),
    )
    cw = 420
    ch = round(420 * res[1] / res[0])
    h360 = round(360 * res[1] / res[0])

    def render_feed(scroll_screen_px: float) -> np.ndarray:
        offset = scroll_screen_px * ch / res[1]
        im = np.full((ch, cw, 3), 255, np.uint8)
        for i in range(7):
            y0 = round(76 + i * 140 - (offset % 140))
            cv2.rectangle(im, (24, y0), (cw - 24, y0 + 120), (252, 249, 247), -1)
            cv2.rectangle(im, (24, y0), (cw - 24, y0 + 120), (236, 228, 220), 2)
            label = f"Feed Card #{i + 1 + int(offset // 140)}"
            cv2.putText(
                im, label, (42, y0 + 36), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (85, 65, 51), 2
            )
        im[:84] = 255
        return cv2.resize(im, (360, h360), interpolation=cv2.INTER_LINEAR)

    analyzer = ScreenAnalyzer(WeaverConfig())
    policy = FeedPolicy()
    before = analyzer.analyze(frame(render_feed(0.0)), s)
    swipe = policy.decide(before, s)
    assert swipe is not None
    delta = swipe.start_px[1] - swipe.end_px[1]
    assert delta == pytest.approx(res[1] * 0.26)
    after = analyzer.analyze(frame(render_feed(delta)), s)
    assert policy.verify(before, after).hit
    # 即使人为注入整数倍周期折叠（2 * pitch），只要卡片序号变化也能识别为已滚动。
    pitch_screen = 140.0 * res[1] / ch
    folded_after = analyzer.analyze(frame(render_feed(pitch_screen * 2.0)), s)
    assert policy.verify(before, folded_after).hit
