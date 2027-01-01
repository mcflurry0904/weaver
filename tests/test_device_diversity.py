"""同时看见四部手机的合成台面。真值只用于画图和断言。"""

import itertools
import math
from dataclasses import replace
from unittest.mock import AsyncMock

import cv2
import httpx
import numpy as np
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pydantic import ValidationError
from test_analyzer_and_policies import feed, frame, grid
from test_drift_calibrator_synthetic import config, rotated, table
from test_phase2_multi_slot_e2e_mock import BASE, KEYS, Matrix, wait

from weaver.api.app import create_app
from weaver.config import WeaverConfig, load_config
from weaver.models import CalibrationPoints, CameraFrame, DriftResult, Slot, Swipe, Tap
from weaver.policies.web_mock_feed import FeedPolicy
from weaver.policies.web_mock_target import TargetPolicy
from weaver.runtime.orchestrator import MultiSlotOrchestrator
from weaver.vision.analyzer import ScreenAnalyzer
from weaver.vision.calibrator import DriftCalibrator, OrientationAnomaly, UnsafeCalibration
from weaver.vision.geometry import check_touch, homography, ordered, project, rectangle

# 分辨率、亮区宽度、左右边框、额头、下巴（毫米），最后三项为位移和顺时针角度。
PHONES = [
    ((720, 1600), 64.8, 2.5, 3, 7.8, 5, -5, 6),
    ((720, 1280), 56.25, 4, 13, 14, -5, 5, -10),
    ((1206, 2622), 67, 1.4, 1.6, 1.6, 5, 5, -6),
    ((1200, 2670), 70, 1.2, 1.4, 1.5, -5, -5, 10),
]


def phone(i):
    size, width, *_ = PHONES[i]
    height = width * size[1] / size[0]
    center = [100 + 200 * (i % 2), 94 + 180 * (i // 2)]
    quad = np.array(rectangle((width, height))) - [width / 2, height / 2] + center
    return Slot(
        slot_id=KEYS[i],
        screen_resolution=size,
        safe_margin_mm=2 + i,
        calibration_points=CalibrationPoints(pixel=rectangle(size), physical_mm=quad.tolist()),
    )


def draw_phone(image, i, quad):
    _, width, side, top, chin, *_ = PHONES[i]
    height = np.linalg.norm(quad[3] - quad[0])
    right, down = (quad[1] - quad[0]) / width, (quad[3] - quad[0]) / height

    def block(left, y, r, bottom, value):
        points = [
            quad[0] + a * right + b * down
            for a, b in ((left, y), (r, y), (r, bottom), (left, bottom))
        ]
        cv2.fillConvexPoly(
            image,
            np.rint(np.array(points) * 3 * 16).astype(np.int32),
            (value,) * 3,
            cv2.LINE_AA,
            shift=4,
        )

    block(-side, -top, width + side, height + chin, 31)
    # 贴着黑边的两侧夹爪和带 USB-C 豁口的底托。
    for x in (-side - 8, width + side):
        block(x, 12, x + 8, height - 15, 14)
    for x in (-side, width - 18 + side):
        block(x, height + chin, x + 18, height + chin + 5, 14)
    block(0, 0, width, height, 254)
    if i == 2:
        block(width / 2 - 10, 2, width / 2 + 10, 7, 8)
    elif i == 3:
        center = np.rint((quad[0] + width / 2 * right + 5 * down) * 3)
        cv2.circle(image, tuple(center.astype(int)), 6, (8, 8, 8), -1, cv2.LINE_AA)


def bench(physical, background=232):
    image = np.full((1200, 1200, 3), background, np.uint8)
    for k, quad in physical.items():
        draw_phone(image, KEYS.index(k), quad)
    return image


def drifted(i):
    return rotated(phone(i), *PHONES[i][-3:])


def check_error(i, points):
    delta = np.array(points) - drifted(i)
    corner = np.linalg.norm(delta, axis=1).max()
    dx, dy = np.subtract(points[1], points[0])
    angle = abs(math.degrees(math.atan2(dy, dx)) - PHONES[i][-1])
    print(f"{PHONES[i][0]} max_corner_mm={corner:.5f} yaw_error_deg={angle:.5f}")
    assert corner < 1 and angle < 0.5


@pytest.mark.parametrize("background", [36, 232])
def test_mixed_bench(background):
    cal = DriftCalibrator(config())
    image = bench({KEYS[i]: drifted(i) for i in range(4)}, background)
    jpeg = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 88])[1]
    view = CameraFrame(cv2.imdecode(jpeg, 1), 1, 1, (200, 385), False)
    for i in range(4):
        slot = phone(i)
        result = cal.measure(view, slot)
        assert result.drifted and result.center_shift_mm == pytest.approx(math.sqrt(50), abs=0.5)
        assert result.calibration.pixel == rectangle(slot.screen_resolution)
        check_error(i, result.calibration.physical_mm)
        slot.calibration_points = result.calibration
        assert not cal.measure(view, slot).drifted


def test_orientation_and_absolute_limit():
    assert load_config().max_auto_yaw_deg == load_config(preset="virtual").max_auto_yaw_deg == 15
    for limit in (0, -1, 90, 180):
        with pytest.raises(ValidationError):
            WeaverConfig(max_auto_yaw_deg=limit)
    cal = DriftCalibrator(config(max_auto_yaw_deg=10))
    s = phone(0)
    for angle in (-10, 10):
        q = rotated(s, 0, 0, angle)
        for perm in itertools.permutations(q):
            assert np.array_equal(ordered(perm), q)
        cal.validate(s, q)
    s.calibration_points = cal.validate(s, rotated(s, 0, 0, 9)).calibration
    with pytest.raises(OrientationAnomaly):
        cal.measure(table(rotated(s, 0, 0, 2)), s)
    with pytest.raises(UnsafeCalibration, match="aspect"):
        cal.validate(
            phone(0).model_copy(update={"screen_resolution": (720, 1280)}),
            np.array(phone(0).calibration_points.physical_mm),
        )


@pytest.mark.parametrize("yaw", [90, 180, 30, -30])
async def test_patch_rechecks_directed_corners(yaw):
    slot = phone(0)
    bad = CalibrationPoints(
        pixel=rectangle(slot.screen_resolution), physical_mm=rotated(slot, 0, 0, yaw).tolist()
    )
    gateway = AsyncMock()
    with pytest.raises(OrientationAnomaly, match="ORIENTATION_ANOMALY"):
        await DriftCalibrator(config()).apply(gateway, "t", slot, DriftResult(bad, 0, 0, True))
    gateway.patch.assert_not_awaited()


@pytest.mark.parametrize("yaw", [90, 30, -30])
def test_bad_anchor_cannot_rotate_camera_map(yaw):
    s = phone(0)
    with pytest.raises(OrientationAnomaly):
        DriftCalibrator(WeaverConfig()).initialize(table(rotated(s, 0, 0, yaw)), [s])


def hand_page(i, taps=None, scroll=0):
    # 手眼固定 360×800 传感器，显示区高度由手机决定。短屏留黑边。
    w, h = PHONES[i][0]
    height = round(360 * h / w)
    page = feed(scroll) if taps is None else grid((165, height // 2 + 17), taps)
    image = np.zeros_like(page)
    height = min(height, image.shape[0])
    y = (image.shape[0] - height) // 2
    image[y : y + height] = page[:height]
    return image


@pytest.mark.parametrize("i", range(4))
def test_per_slot_pixels_and_margin(i):
    s = phone(i)
    w, h = s.screen_resolution
    analyzer = ScreenAnalyzer(config())
    before, after = (analyzer.analyze(frame(hand_page(i, taps=n)), s) for n in (0, 1))
    tap = TargetPolicy().decide(before, s)
    assert tap.pixel_xy == pytest.approx((w * 165 / 360, h / 2 + w * 17 / 360), abs=7)
    assert before.from_screen(s, tap.pixel_xy) == pytest.approx(before.target)
    assert TargetPolicy().verify(before, after)
    check_touch(s, tap)
    height = round(360 * h / w)
    feed_before, feed_after = (
        analyzer.analyze(frame(hand_page(i, scroll=d)), s) for d in (0, round(height * 0.3))
    )
    swipe = FeedPolicy().decide(feed_before, s)
    assert swipe.start_px == (w * 0.6, h * 0.63)
    assert swipe.end_px == (w * 0.6, h * 0.37)
    assert FeedPolicy().verify(feed_before, feed_after)
    check_touch(s, swipe)
    edge = (w * (s.safe_margin_mm - 0.1) / PHONES[i][1], h / 2)
    for unsafe in (
        Tap(phone_id=s.slot_id, pixel_xy=edge),
        Swipe(phone_id=s.slot_id, start_px=swipe.start_px, end_px=edge),
    ):
        with pytest.raises(ValueError, match="safe margin"):
            check_touch(s, unsafe)


@pytest.mark.parametrize("i", range(4))
def test_resampled_mock_pages(i):
    slot = phone(i)
    w, h = slot.screen_resolution
    analyzer = ScreenAnalyzer(config())

    def observe(page):
        return analyzer.analyze(frame(cv2.resize(page, (w, h))), slot)

    for inline in (False, True):
        before, after = (observe(grid((162, 419), n, inline)) for n in (0, 1))
        tap = TargetPolicy().decide(before, slot)
        assert tap.pixel_xy == pytest.approx((0.45 * w, 419 * h / 800), abs=7)
        assert TargetPolicy().verify(before, after)
    assert FeedPolicy().verify(observe(feed(0)), observe(feed(240)))


def test_short_screen_feed_with_wide_spacing():
    # 短屏上滑 192，标题间距为 160，只能观察到 32 像素的相位移动。
    obs = ScreenAnalyzer(config()).analyze(frame(hand_page(1)), phone(1))
    before = replace(obs, cards=(115, 275, 435, 595))
    after = replace(obs, cards=(83, 243, 403, 563))
    assert FeedPolicy().verify(before, after).shift_px == 32
    assert (
        FeedPolicy()
        .verify(replace(obs, cards=(115, 255, 395)), replace(obs, cards=(83, 223, 363)))
        .shift_px
        == 32
    )
    assert not FeedPolicy().verify(
        replace(obs, cards=(83, 223, 363)), replace(obs, cards=(115, 255, 395))
    )
    assert not FeedPolicy().verify(before, replace(obs, cards=(114, 274, 434, 594)))


class MixedRack(Matrix):
    def __init__(self):
        super().__init__(phone(0))
        self.matrix = {KEYS[i]: phone(i) for i in range(4)}
        self.physical = {KEYS[i]: drifted(i) for i in range(4)}
        self.power = {k: self.power[k] for k in self.matrix}

    def sentry_image(self):
        return bench(self.physical)

    def hand_image(self, k):
        i = KEYS.index(k)
        if i % 2:
            w, h = self.matrix[k].screen_resolution
            return hand_page(i, scroll=round(0.3 * h * 360 / w) * self.counts[k])
        return hand_page(i, taps=self.counts[k])


@pytest.fixture
async def mixed(tmp_path):
    m = MixedRack()
    app = web.Application()
    app.router.add_get("/ws/v1/racks/rack_01/events", m.events)
    app.router.add_route("*", BASE + "/{path:.*}", m.rest)
    app.router.add_get("/api/cameras/{name}/snapshot.jpg", m.snapshot)
    async with TestServer(app) as server:
        cfg = m.cfg = config(
            gateway_url=str(server.make_url("/")).rstrip("/"),
            artifacts=tmp_path,
            storage={"path": tmp_path / "test.db"},
            top_marker_px={KEYS[2]: (603, 81), KEYS[3]: (600, 95)},
            scheduler=dict(
                autostart=True,
                seed=42,
                policies=dict.fromkeys(KEYS[1:4:2], "feed_scroll"),
                switch_floor_ms=2,
                jitter_ms=6,
                rapid_mm_s=100000,
                cooldown_ms=100,
                intra_burst_median_ms=0,
            ),
            settle_ms=2,
            poll_ms=2,
            max_age_ms=2000,
        )
        rt = MultiSlotOrchestrator(cfg)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(cfg, rt)), base_url="http://test"
        ) as api:
            try:
                yield m, rt, api
            finally:
                await rt.close()


async def test_mixed_rack_closed_loop(mixed):
    m, rt, api = mixed
    await rt.start()
    await wait(lambda: rt.ready and all(f.data.completed for f in rt.slots.values()))
    await api.post(BASE + "/pause")
    await wait(lambda: rt.current is None)
    assert sorted(m.patches) == KEYS[:4] and not m.collisions
    for i, (key, s) in enumerate(m.matrix.items()):
        check_error(i, s.calibration_points.physical_mm)
        assert s.calibration_points.pixel == rectangle(s.screen_resolution)
        action = next(a for a in m.calls if a.get("phone_id") == key)
        w, h = s.screen_resolution
        if i % 2:
            assert action["start_px"] == [0.6 * w, 0.63 * h]
            assert action["end_px"] == [0.6 * w, 0.37 * h]
        else:
            assert action["pixel_xy"] == pytest.approx([165 * w / 360, h / 2 + 17 * w / 360], abs=7)


@pytest.mark.parametrize("yaw", [90, 180, 30])
async def test_bad_orientation_isolated(mixed, yaw):
    m, rt, api = mixed
    k = KEYS[2]
    # 180° 样本中，固定的顶部灵动岛随亮区一起转到底部。
    m.physical[k] = rotated(phone(2), 5, 5, yaw)
    await rt.start()
    await wait(lambda: rt.ready and rt.slots[k].data.faulted)
    trace = rt.slots[k].data.last_trace_id
    await wait(lambda: rt.current is None or rt.current.slot_id != k)
    events = (await api.get("/api/v1/traces/" + trace)).json()["events"]
    assert any(e["event"] == "ORIENTATION_ANOMALY" and e["payload"]["slot"] == k for e in events)
    assert (await api.post(BASE + "/slots/" + k + "/tasks", json={})).status_code == 409
    await wait(lambda: rt.slots[KEYS[0]].data.completed)
    assert k not in m.patches and not any(a.get("phone_id") == k for a in m.calls)


def test_v1_open_acrylic_chassis_eight_slots_and_fail_closed():
    """黑底板带浅色透光导向槽 + 4 款异构紧凑排布 8 槽手机的回归与异常拦截测试。"""
    # 模拟 V1 开放式无风扇哑光黑亚克力底盘 2x4 紧凑布局（列距 ~104 mm，后排接近 Y=397 mm）。
    specs = [
        ("phone_01", (1206, 2622), (5.44, 25.84, 74.06, 172.56), (1.4, 1.6, 1.6), "island"),
        ("phone_02", (720, 1600), (110.6, 9.2, 181.9, 166.2), (2.5, 3.0, 7.8), "notch"),
        ("phone_03", (1200, 2670), (213.38, 23.08, 281.82, 172.62), (1.2, 1.4, 1.5), "hole"),
        ("phone_04", (720, 1280), (319.0, 49.0, 381.0, 160.0), (4.0, 13.0, 14.0), "classic"),
        ("phone_05", (1200, 2670), (5.38, 247.08, 73.82, 396.62), (1.2, 1.4, 1.5), "hole"),
        ("phone_06", (720, 1280), (111.0, 273.0, 173.0, 384.0), (4.0, 13.0, 14.0), "classic"),
        ("phone_07", (1206, 2622), (213.44, 249.84, 282.06, 396.56), (1.4, 1.6, 1.6), "island"),
        ("phone_08", (720, 1600), (318.6, 233.2, 389.9, 390.2), (2.5, 3.0, 7.8), "notch"),
    ]
    slots = [
        Slot(
            slot_id=sid,
            screen_resolution=res,
            safe_margin_mm=2.0,
            calibration_points=CalibrationPoints(
                pixel=rectangle(res),
                physical_mm=((x0, y0), (x1, y0), (x1, y1), (x0, y1)),
            ),
        )
        for sid, res, (x0, y0, x1, y1), _, _ in specs
    ]

    # 新版 V1 俯视视野（无风扇后屏面距相机更远，[0..400] mm 映射到 [361..919, 81..639] px）。
    mm_to_px = homography(
        ((0, 0), (400, 0), (400, 400), (0, 400)),
        ((361.0, 81.0), (919.0, 81.0), (919.0, 639.0), (361.0, 639.0)),
    )

    def draw_v1_scene(
        poses: dict[str, np.ndarray],
        *,
        missing: set[str] | None = None,
        occlude_slot: str | None = None,
    ) -> np.ndarray:
        missing = missing or set()
        # 浅白桌面背景（248）上铺哑光黑亚克力底板（36），左右留白边模拟开放机架。
        im = np.full((720, 1280, 3), 248, np.uint8)
        cv2.rectangle(im, (330, 22), (950, 672), (36, 36, 36), -1)

        def fill_mm(quad_mm: list[tuple[float, float]], color: tuple[int, int, int]) -> None:
            pts = np.rint(project(mm_to_px, quad_mm) * 16).astype(np.int32)
            cv2.fillConvexPoly(im, pts, color, cv2.LINE_AA, shift=4)

        for slot, (_, _, (x0, y0, x1, y1), (side, top, chin), style) in zip(
            slots, specs, strict=True
        ):
            cx = (x0 + x1) / 2
            # 顶部 3 条竖向亚克力导向透白长槽、底部充电穿线白槽与两侧夹爪透白槽孔。
            for dx in (-14.0, 0.0, 14.0):
                fill_mm(
                    [(cx + dx - 3, y0 - 26), (cx + dx + 3, y0 - 26), (cx + dx + 3, y0 - 4), (cx + dx - 3, y0 - 4)],
                    (252, 252, 252),
                )
            fill_mm(
                [(cx - 12, y1 + 4), (cx + 12, y1 + 4), (cx + 12, y1 + 9), (cx - 12, y1 + 9)],
                (252, 252, 252),
            )
            # 紧贴极窄黑边外侧（约 1~2 px）的夹爪螺孔与横向调节透白槽。
            cy = (y0 + y1) / 2
            for sx in (x0 - side - 5.5, x1 + side + 1.5):
                fill_mm(
                    [(sx, cy - 3.5), (sx + 4.0, cy - 3.5), (sx + 4.0, cy + 3.5), (sx, cy + 3.5)],
                    (252, 252, 252),
                )
            if slot.slot_id in missing:
                continue
            q = poses[slot.slot_id]
            w_mm = float(np.linalg.norm(q[1] - q[0]))
            h_mm = float(np.linalg.norm(q[3] - q[0]))
            right = (q[1] - q[0]) / w_mm
            down = (q[3] - q[0]) / h_mm

            def rect_local(
                left: float,
                top_y: float,
                r: float,
                bot_y: float,
                val: int,
                origin: np.ndarray = q[0],
                right_vec: np.ndarray = right,
                down_vec: np.ndarray = down,
            ) -> None:
                pts_mm = [
                    tuple((origin + a * right_vec + b * down_vec).tolist())
                    for a, b in ((left, top_y), (r, top_y), (r, bot_y), (left, bot_y))
                ]
                fill_mm(pts_mm, (val, val, val))

            rect_local(-side, -top, w_mm + side, h_mm + chin, 28)
            rect_local(0.0, 0.0, w_mm, h_mm, 254)
            if style == "island":
                rect_local(w_mm / 2 - 10, 2.0, w_mm / 2 + 10, 6.5, 16)
            elif style == "hole":
                c_px = np.rint(project(mm_to_px, [q[0] + w_mm / 2 * right + 4.5 * down])[0])
                cv2.circle(im, (int(c_px[0]), int(c_px[1])), 3, (16, 16, 16), -1, cv2.LINE_AA)
            elif style == "notch":
                rect_local(w_mm / 2 - 5, 0.0, w_mm / 2 + 5, 4.5, 28)
            if slot.slot_id == occlude_slot:
                rect_local(-2.0, h_mm * 0.25, w_mm + 2.0, h_mm * 0.70, 20)

        jpeg = cv2.imencode(".jpg", im, [cv2.IMWRITE_JPEG_QUALITY, 90])[1]
        return np.asarray(cv2.imdecode(jpeg, cv2.IMREAD_COLOR), np.uint8)

    # 验证默认停车位与遮挡判定。
    cfg = load_config(preset="virtual")
    assert load_config().park_mm == cfg.park_mm == (0, 0)
    cal = DriftCalibrator(cfg)
    assert all(not cal.watcher.occluded_at((0.0, 0.0), s) for s in slots)
    assert cal.watcher.occluded_at((210.6, 0.0), slots[2])
    assert cal.watcher.occluded_at((210.75, 220.0), slots[6])
    for s in slots:
        cx, cy = np.mean(s.calibration_points.physical_mm, axis=0)
        pt_single = cal.watcher.park_point([s], near_mm=(float(cx), float(cy)))
        assert pt_single[0] in (0.0, cfg.workspace_mm[0]) and pt_single[1] == 0.0
        assert not cal.watcher.occluded_at(pt_single, s)
        assert cal.watcher.park_point(slots, near_mm=(float(cx), float(cy))) == (0.0, 0.0)
    assert all(cal.watcher.occluded_at((200.0, 385.0), s) for s in slots[4:])
    legacy_cfg = cfg.model_copy(update={"park_mm": (200.0, 385.0)})
    assert DriftCalibrator(legacy_cfg).watcher.park_point(slots) == (0.0, 0.0)

    # 8 槽同帧（含 phone_02 与 phone_07 注入漂移）在旧 virtual 静态参考下纯视觉自适应锁定。
    poses = {s.slot_id: np.asarray(s.calibration_points.physical_mm) for s in slots}
    poses["phone_02"] = rotated(slots[1], dx=4.0, dy=-3.0, yaw=5.0)
    poses["phone_07"] = rotated(slots[6], dx=-3.5, dy=-4.0, yaw=-6.0)
    frame_ok = CameraFrame(draw_v1_scene(poses), 1, 1, (0.0, 0.0), False)
    cal.initialize(frame_ok, slots)
    for slot in slots:
        res = cal.measure(frame_ok, slot)
        truth = poses[slot.slot_id]
        corner_err = float(np.linalg.norm(np.asarray(res.calibration.physical_mm) - truth, axis=1).max())
        expected_yaw = 5.0 if slot.slot_id == "phone_02" else (-6.0 if slot.slot_id == "phone_07" else 0.0)
        assert corner_err < 1.0
        assert abs(res.yaw_delta_deg - expected_yaw) < 0.5
        assert res.drifted == (slot.slot_id in {"phone_02", "phone_07"})

    # 异常空槽拦截（仅剩黑底板与透白导向槽/穿线槽，不得误认白槽为屏幕），其余 7 槽仍可正常初始化。
    nominal_poses = {s.slot_id: np.asarray(s.calibration_points.physical_mm) for s in slots}
    empty_frame = CameraFrame(draw_v1_scene(nominal_poses, missing={"phone_04"}), 2, 2, (0.0, 0.0), False)
    with pytest.raises(UnsafeCalibration, match="expected one plausible screen"):
        cal.measure(empty_frame, slots[3])
    cal_partial = DriftCalibrator(cfg)
    cal_partial.initialize(empty_frame, slots)
    for slot in slots:
        if slot.slot_id == "phone_04":
            with pytest.raises(UnsafeCalibration, match="expected one plausible screen"):
                cal_partial.measure(empty_frame, slot)
        else:
            assert not cal_partial.measure(empty_frame, slot).drifted

    # 大面积遮挡 Fail-Closed 拦截。
    occ_frame = CameraFrame(draw_v1_scene(nominal_poses, occlude_slot="phone_07"), 3, 3, (0.0, 0.0), False)
    with pytest.raises(UnsafeCalibration):
        cal.measure(occ_frame, slots[6])


def test_feed_swipe_duration_heterogeneous_devices():
    """四款异构机型（含 16:9 短屏）随机滑动时长均在合法物理速度范围内且有自然方差。"""
    policy = FeedPolicy(seed=2026)
    analyzer = ScreenAnalyzer(config())
    for i in range(4):
        s = phone(i)
        obs = analyzer.analyze(frame(hand_page(i, scroll=0)), s)
        durations = []
        speeds = []
        for _ in range(60):
            swipe = policy.decide(obs, s)
            assert swipe is not None and swipe.duration_ms is not None
            cal = s.calibration_points
            pts_mm = project(
                homography(cal.pixel, cal.physical_mm), [swipe.start_px, swipe.end_px]
            )
            stroke_mm = float(np.linalg.norm(pts_mm[1] - pts_mm[0]))
            speed_mm_s = stroke_mm / (swipe.duration_ms / 1000.0)
            durations.append(swipe.duration_ms)
            speeds.append(speed_mm_s)
        assert all(380.0 <= d <= 680.0 for d in durations), (s.screen_resolution, durations[:5])
        assert all(52.0 <= v <= 82.6 for v in speeds), (s.screen_resolution, speeds[:5])
        mean_d = sum(durations) / len(durations)
        std_d = math.sqrt(sum((d - mean_d) ** 2 for d in durations) / len(durations))
        assert std_d > 20.0, (s.screen_resolution, std_d)
        if s.screen_resolution[1] / s.screen_resolution[0] >= 2.0:
            assert all(450.0 <= d <= 680.0 for d in durations)
