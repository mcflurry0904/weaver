import cv2
import numpy as np
import pytest

from weaver.config import HandMount, WeaverConfig, load_config
from weaver.models import CalibrationPoints, CameraFrame, ScreenObservation, Slot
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
    assert policy.decide(before, slot).dwell_ms is None
    assert TargetPolicy(dwell_ms=80).decide(before, slot).dwell_ms == 80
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
    policy = FeedPolicy(seed=7)
    before = policy.observe(analyzer, frame(feed(0)), slot)
    assert TargetPolicy().decide(before, slot) is None
    swipe = policy.decide(before, slot)
    assert swipe is not None
    assert swipe.start_px == (648.0, 1512.0)
    assert swipe.end_px == (648.0, 888.0)
    assert swipe.duration_ms is not None
    samples = [policy.decide(before, slot).duration_ms for _ in range(30)]
    assert all(d is not None and 460.0 <= d <= 680.0 for d in samples)
    assert len(set(samples)) > 10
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


def _make_16_9_obs(cards: tuple[float, ...], image: np.ndarray | None = None) -> ScreenObservation:
    canvas = np.full((640, 360, 3), 255, np.uint8) if image is None else image
    return ScreenObservation(canvas, 123, cards=cards)


def test_feed_legacy_compact_16_9_real_failure_samples():
    policy = FeedPolicy()
    # phone_04 实测失败样本：[138, 260.5, 382] -> [101, 223, 345]（一致上移约 37.0 px）
    res_04 = policy.verify(
        _make_16_9_obs((138.0, 260.5, 382.0)),
        _make_16_9_obs((101.0, 223.0, 345.0)),
    )
    assert res_04.hit is True
    assert res_04.signal == "card_phase"
    assert res_04.shift_px == pytest.approx((37.0 + 37.5 + 37.0) / 3)

    # phone_06 实测失败样本：[75, 196.5, 318.5] -> [162, 284, 406]（2 组卡片一致上移 34.5 px）
    res_06 = policy.verify(
        _make_16_9_obs((75.0, 196.5, 318.5)),
        _make_16_9_obs((162.0, 284.0, 406.0)),
    )
    assert res_06.hit is True
    assert res_06.signal == "card_phase"
    assert res_06.shift_px == pytest.approx(34.5)


def test_feed_legacy_compact_16_9_jitter_sweep():
    policy = FeedPolicy()
    pitch = 122.0
    nominal = 640 * 0.26
    before_cards = (138.0, 260.0, 382.0, 504.0)
    before = _make_16_9_obs(before_cards)

    # 坐标级：在名义位移 0.26 * 640 上叠加 [-20, +20] px 拟人抖动全区间均应命中。
    for jitter in range(-20, 21):
        delta = (nominal + jitter) % pitch
        shifted = tuple(y - delta for y in before_cards)
        after = _make_16_9_obs(shifted)
        res = policy.verify(before, after)
        assert res.hit is True and res.signal == "card_phase", f"jitter={jitter}, delta={delta}"

    # 小余量分支（8.0 < shift <= 19.2，如 pitch=140 时名义余量 26.4 px 叠加负向抖动至 14.0 px）。
    res_small = policy.verify(
        _make_16_9_obs((115.0, 255.0, 395.0)),
        _make_16_9_obs((101.0, 241.0, 381.0)),
    )
    assert res_small.hit is True and res_small.signal == "card_phase"

    # 端到端渲染 420 -> 360x640：覆盖 -20..+20 canvas px 抖动。
    res = (720, 1280)
    s = Slot(
        slot_id="phone_04",
        screen_resolution=res,
        safe_margin_mm=2.0,
        calibration_points=CalibrationPoints(
            pixel=rectangle(res), physical_mm=((20, 20), (76.25, 20), (76.25, 131), (20, 131))
        ),
    )
    cw, ch, h360 = 420, round(420 * res[1] / res[0]), round(360 * res[1] / res[0])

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
    obs_before = analyzer.analyze(frame(render_feed(0.0)), s)
    for jitter_canvas in range(-20, 21, 2):
        scroll_screen = res[1] * 0.26 + jitter_canvas * 2.0
        obs_after = analyzer.analyze(frame(render_feed(scroll_screen)), s)
        result = policy.verify(obs_before, obs_after)
        assert result.hit is True and result.signal == "card_phase", f"jitter_canvas={jitter_canvas}"


def test_feed_stationary_jitter_and_reverse_swipe_rejected():
    policy = FeedPolicy()
    base = _make_16_9_obs((138.0, 260.5, 382.0))

    # 静止帧与微幅抖动（0 ~ 4 px，含正负方向）均必须判 no_scroll。
    for delta in (0.0, 0.5, 1.0, 2.0, 3.0, 4.0, -1.0, -2.0, -3.0):
        after = _make_16_9_obs(tuple(y - delta for y in base.cards))
        res = policy.verify(base, after)
        assert res.hit is False and res.signal == "no_scroll", f"delta={delta}"

    # 渲染后的微幅抖动（0..3 canvas px）在 360x640 和 360x800（pitch=120）上均必须判 no_scroll。
    for size in ((720, 1280), (720, 1600)):
        s = Slot(
            slot_id="phone_06",
            screen_resolution=size,
            safe_margin_mm=2.0,
            calibration_points=CalibrationPoints(
                pixel=rectangle(size), physical_mm=((20, 20), (92, 20), (92, 180), (20, 180))
            ),
        )
        cw, ch, h360 = 420, round(420 * size[1] / size[0]), round(360 * size[1] / size[0])

        def render_static(
            offset_canvas: float, cw: int = cw, ch: int = ch, h360: int = h360
        ) -> np.ndarray:
            offset = offset_canvas * ch / h360
            im = np.full((ch, cw, 3), 255, np.uint8)
            for i in range(8):
                y0 = round(76 + i * 140 - (offset % 140))
                cv2.rectangle(im, (24, y0), (cw - 24, y0 + 120), (252, 249, 247), -1)
                cv2.putText(
                    im,
                    f"Feed Card #{i + 1}",
                    (42, y0 + 36),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.55,
                    (85, 65, 51),
                    2,
                )
            im[:84] = 255
            return cv2.resize(im, (360, h360), interpolation=cv2.INTER_LINEAR)

        analyzer = ScreenAnalyzer(WeaverConfig())
        obs_b = analyzer.analyze(frame(render_static(0.0)), s)
        for jitter_canvas in (0, 1, 2, 3):
            obs_a = analyzer.analyze(frame(render_static(float(jitter_canvas))), s)
            res = policy.verify(obs_b, obs_a)
            assert res.hit is False and res.signal == "no_scroll", f"size={size}, j={jitter_canvas}"

    # 反向滑动：两条实测样本倒放均必须判 no_scroll。
    rev_04 = policy.verify(
        _make_16_9_obs((101.0, 223.0, 345.0)),
        _make_16_9_obs((138.0, 260.5, 382.0)),
    )
    assert rev_04.hit is False and rev_04.signal == "no_scroll"
    rev_06 = policy.verify(
        _make_16_9_obs((162.0, 284.0, 406.0)),
        _make_16_9_obs((75.0, 196.5, 318.5)),
    )
    assert rev_06.hit is False and rev_06.signal == "no_scroll"

    # 常见反向（下移）幅度均必须判 no_scroll。
    for down_px in (5.0, 12.0, 20.0, 30.0, 42.0):
        res = policy.verify(base, _make_16_9_obs(tuple(y + down_px for y in base.cards)))
        assert res.hit is False and res.signal == "no_scroll", f"down_px={down_px}"

    # 异常非正 pitch 保护。
    deg = policy.verify(_make_16_9_obs((200.0, 200.0)), _make_16_9_obs((160.0, 160.0)))
    assert deg.hit is False and deg.signal == "no_scroll"
