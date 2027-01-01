import json

import cv2
import httpx
import numpy as np
import pytest

from weaver.clients.gateway import GatewayClient
from weaver.config import WeaverConfig, load_config
from weaver.models import CalibrationPoints, CameraFrame
from weaver.vision.calibrator import DriftCalibrator, UnsafeCalibration, expand
from weaver.vision.geometry import project, rectangle


def rotated(slot, dx=6, dy=-4, yaw=5):
    old = np.asarray(slot.calibration_points.physical_mm)
    theta = np.deg2rad(yaw)
    c, s = np.cos(theta), np.sin(theta)
    return (old - old.mean(axis=0)) @ np.array([[c, s], [-s, c]]) + old.mean(axis=0) + [dx, dy]


def table(*screens, y=380):
    im = np.zeros((1200, 1200, 3), np.uint8)
    for points in screens:
        cv2.fillConvexPoly(im, np.rint(points * 3).astype(np.int32), (255, 255, 255))
    return CameraFrame(im, 1, 1, (20, y), False)


def config(**kw):
    return WeaverConfig(
        references=CalibrationPoints(
            pixel=rectangle((1200, 1200)), physical_mm=rectangle((400, 400))
        ),
        **kw,
    )


async def test_recover_and_patch(slot):
    truth = rotated(slot)
    cfg = config()
    cal = DriftCalibrator(cfg)
    result = cal.measure(table(truth), slot)
    error = np.linalg.norm(np.array(result.calibration.physical_mm) - truth, axis=1)
    print(
        f"max corner error {max(error):.4f} mm; yaw error {abs(result.yaw_delta_deg - 5):.4f} deg"
    )
    assert result.drifted and max(error) < 1 and abs(result.yaw_delta_deg - 5) < 0.5

    def handle(req):
        assert req.method == "PATCH" and req.url.path == "/api/v1/racks/rack_01/slots/phone_01"
        body = json.loads(req.content)
        assert body == {"calibration_points": result.calibration.model_dump(mode="json")}
        assert body["calibration_points"]["pixel"] == [[0, 0], [1080, 0], [1080, 2400], [0, 2400]]
        return httpx.Response(200, json={"trace_id": "t", "slot": slot.model_dump() | body})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        updated = await cal.apply(GatewayClient(cfg, http), "t", slot, result)
        assert not cal.measure(table(truth), updated).drifted


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_bootstrap(slot, count):
    slots = []
    for i in range(count):
        points = np.asarray(slot.calibration_points.physical_mm) + [i * 90, 0]
        slots.append(
            slot.model_copy(
                update={
                    "slot_id": str(i),
                    "calibration_points": CalibrationPoints(
                        pixel=slot.calibration_points.pixel, physical_mm=points.tolist()
                    ),
                }
            )
        )
    cal = DriftCalibrator(WeaverConfig(anchor_slots=("0",)))
    frame = table(*(np.asarray(s.calibration_points.physical_mm) for s in slots))
    h = cal.initialize(frame, slots)
    assert np.allclose(project(h, rectangle((1200, 1200))), rectangle((400, 400)), atol=0.001)
    assert cal.initialize(table(rotated(slot)), slots) is h
    assert cal.measure(table(rotated(slot)), slot).drifted


def test_virtual_geometry(slot):
    cfg = load_config(preset="virtual")
    cal = DriftCalibrator(cfg)
    q = project(np.linalg.inv(cal.img_to_mm), expand(rotated(slot), -cfg.bezel_mm))
    im = np.full((720, 1280, 3), 193, np.uint8)
    for x in range(0, 1280, 15):
        cv2.line(im, (x, 0), (x, 719), (236, 236, 236))
    cv2.polylines(im, [np.rint(q).astype(np.int32)], True, (40, 40, 40), 8)
    cv2.fillConvexPoly(im, np.rint(q).astype(np.int32), (255, 255, 255))
    result = cal.measure(CameraFrame(im, 2, 3, (200, 385), False), slot)
    assert np.max(np.linalg.norm(result.calibration.physical_mm - rotated(slot), axis=1)) < 1
    assert abs(result.yaw_delta_deg - 5) < 0.5


@pytest.mark.parametrize("yaw", [5, -5])
def test_rendered_aperture_with_unequal_insets(slot, yaw):
    # The released scene maps a 68 x 154 mm aperture onto a 72 x 160 mm body.
    cal = DriftCalibrator(load_config(preset="virtual").model_copy(update={"bezel_mm": 2}))
    truth = rotated(slot, yaw=yaw)
    center = truth.mean(axis=0)
    edge = truth - center
    horizontal = (truth[1] - truth[0]) / 72
    vertical = (truth[3] - truth[0]) / 160
    visible = (
        truth
        - np.sign(edge @ horizontal)[:, None] * 2 * horizontal
        - np.sign(edge @ vertical)[:, None] * 3 * vertical
    )
    pixels = project(np.linalg.inv(cal.img_to_mm), visible) - 0.5
    im = np.full((720, 1280, 3), 191, np.uint8)
    for x in range(0, 1280, 15):
        cv2.line(im, (x, 0), (x, 719), (233, 230, 230))
    poly = np.rint(pixels * 16).astype(np.int32)
    cv2.polylines(im, [poly], True, (39, 30, 18), 7, cv2.LINE_AA, shift=4)
    cv2.fillConvexPoly(im, poly, (255, 255, 255), cv2.LINE_AA, shift=4)
    cv2.line(im, (350, 78), (520, 370), (139, 139, 139), 1, cv2.LINE_AA)
    jpeg = cv2.imencode(".jpg", im, [cv2.IMWRITE_JPEG_QUALITY, 88])[1]
    result = cal.measure(CameraFrame(cv2.imdecode(jpeg, 1), 1, 1, (200, 385), False), slot)
    actual = np.array(result.calibration.physical_mm)
    assert result.drifted and np.max(np.linalg.norm(actual - truth, axis=1)) < 1
    assert abs(result.yaw_delta_deg - yaw) < 0.5
    assert np.linalg.norm(actual[0] - actual[3]) == pytest.approx(160)


def test_rigid_fit_cannot_hide_invalid_measurement(slot):
    cal = DriftCalibrator(config())
    q = rotated(slot)
    smaller = q.mean(axis=0) + (q - q.mean(axis=0)) * 0.955
    with pytest.raises(UnsafeCalibration):
        cal.measure(table(smaller), slot)


def test_triggers(slot):
    cal = DriftCalibrator(config())
    frame = table(np.asarray(slot.calibration_points.physical_mm))
    assert cal.measure(table(rotated(slot, 0, 0, 2)), slot).drifted
    assert cal.measure(table(rotated(slot, 3, 0, 0)), slot).drifted
    assert not cal.record_tap(slot.slot_id, False)
    assert not cal.record_tap("other", False)
    assert cal.record_tap(slot.slot_id, False)
    assert cal.measure(frame, slot).drifted
    assert not cal.record_tap(slot.slot_id, True)
    assert not cal.measure(frame, slot).drifted


def test_reject(slot):
    cal = DriftCalibrator(config())
    q = rotated(slot)
    bad = q.copy()
    bad[2] += [35, 0]
    for points in [q + [0, -20], q * 1.3, q * [1.11, 0.91], bad, q[::-1], q + [60, 0], q * 0]:
        with pytest.raises(UnsafeCalibration):
            cal.validate(slot, points)
    cut = table(q)
    cut.image[180:250, :] = 0
    hidden = table(q)
    hidden.image[150:340, 130:220] = 0
    for frame in [hidden, cut, table(q, y=100), table(bad), table()]:
        with pytest.raises(UnsafeCalibration):
            cal.measure(frame, slot)
    for frame in [table(q, y=100), table()]:
        with pytest.raises(UnsafeCalibration):
            DriftCalibrator(WeaverConfig()).initialize(frame, [slot])


def test_bright_tray_keeps_all_geometry_checks(slot):
    truth = rotated(slot)
    frame = table(truth)
    frame.image[frame.image == 0] = 230
    cal = DriftCalibrator(config())
    measured = cal.measure(frame, slot)
    assert measured.drifted
    assert np.allclose(measured.calibration.physical_mm, truth, atol=0.5)
    bad = table(truth * 0.8)
    bad.image[bad.image == 0] = 230
    with pytest.raises(UnsafeCalibration):
        cal.measure(bad, slot)


def test_match_slots_subset_with_rotation(slot):
    slots = []
    for i in range(8):
        pts = np.asarray(slot.calibration_points.physical_mm) + [90 * (i % 4), 190 * (i // 4)]
        slots.append(
            slot.model_copy(
                update={
                    "slot_id": f"phone_{i + 1:02}",
                    "calibration_points": CalibrationPoints(
                        pixel=slot.calibration_points.pixel, physical_mm=pts.tolist()
                    ),
                }
            )
        )
    theta = np.deg2rad(12.0)
    rot = np.array([[np.cos(theta), np.sin(theta)], [-np.sin(theta), np.cos(theta)]])
    present = [0, 1, 2, 4, 5, 6, 7]
    candidates = [
        (np.asarray(slots[i].calibration_points.physical_mm) @ rot) * 1.4 + [150.0, 80.0]
        for i in present
    ]
    cal = DriftCalibrator(WeaverConfig())
    pairs = cal._match_slots(slots, candidates)
    assert pairs == list(enumerate(range(len(present)))) or pairs == [
        (slot_idx, cand_idx) for cand_idx, slot_idx in enumerate(present)
    ]


def test_colorful_social_screen_with_clamp_reflection(slot):
    truth = rotated(slot, dx=5, dy=-3, yaw=4)
    im = np.full((1200, 1200, 3), 38, np.uint8)
    px = np.rint(truth * 3).astype(np.int32)
    cv2.fillConvexPoly(im, px, (250, 250, 250))

    # Draw saturated colorful media cards covering >40% of the white interior.
    def poly(u0, v0, u1, v1):
        pts = []
        for u, v in ((u0, v0), (u1, v0), (u1, v1), (u0, v1)):
            top = truth[0] * (1 - u) + truth[1] * u
            bot = truth[3] * (1 - u) + truth[2] * u
            pts.append(top * (1 - v) + bot * v)
        return np.rint(np.asarray(pts) * 3).astype(np.int32)

    cv2.fillConvexPoly(im, poly(0.08, 0.12, 0.92, 0.34), (40, 175, 235))
    cv2.fillConvexPoly(im, poly(0.08, 0.40, 0.92, 0.62), (210, 90, 200))
    cv2.fillConvexPoly(im, poly(0.08, 0.68, 0.92, 0.90), (150, 195, 50))

    # Attach a bright metallic clamp reflection directly to the top bezel.
    mid_top = np.rint(((truth[0] + truth[1]) / 2) * 3).astype(np.int32)
    cv2.circle(im, (int(mid_top[0]), int(mid_top[1]) - 6), 14, (190, 190, 190), -1)

    cal = DriftCalibrator(config())
    result = cal.measure(CameraFrame(im, 1, 1, (20, 380), False), slot)
    error = np.linalg.norm(np.array(result.calibration.physical_mm) - truth, axis=1)
    assert result.drifted
    assert max(error) < 1.0
    assert abs(result.yaw_delta_deg - 4.0) < 0.5

    # A hollow white bezel frame with a black interior must still be rejected.
    hollow = np.full((1200, 1200, 3), 38, np.uint8)
    cv2.fillConvexPoly(hollow, px, (250, 250, 250))
    cv2.fillConvexPoly(hollow, poly(0.10, 0.10, 0.90, 0.90), (15, 15, 15))
    with pytest.raises(UnsafeCalibration):
        cal.measure(CameraFrame(hollow, 2, 2, (20, 380), False), slot)


def test_blue_header_screen_with_dark_silver_bezel(slot):
    truth = rotated(slot, dx=0.0, dy=0.0, yaw=0.0)
    im = np.full((1200, 1200, 3), 38, np.uint8)
    px = np.rint(truth * 3).astype(np.int32)
    # Dark silver outer frame / clamp (gray=125) hugging the screen edges
    cv2.fillConvexPoly(
        im,
        np.rint(
            np.array(
                [
                    [truth[0, 0] - 4, truth[0, 1] - 6],
                    [truth[1, 0] + 4, truth[1, 1] - 6],
                    [truth[2, 0] + 4, truth[2, 1] + 6],
                    [truth[3, 0] - 4, truth[3, 1] + 6],
                ]
            )
            * 3
        ).astype(np.int32),
        (125, 125, 125),
    )
    cv2.fillConvexPoly(im, px, (249, 245, 241))

    # Bright sky-blue QQ header (#0EA5E9 in BGR: (233, 165, 14)) covering top 11%
    def poly(u0, v0, u1, v1):
        pts = []
        for u, v in ((u0, v0), (u1, v0), (u1, v1), (u0, v1)):
            top = truth[0] * (1 - u) + truth[1] * u
            bot = truth[3] * (1 - u) + truth[2] * u
            pts.append(top * (1 - v) + bot * v)
        return np.rint(np.asarray(pts) * 3).astype(np.int32)

    cv2.fillConvexPoly(im, poly(0.0, 0.0, 1.0, 0.11), (233, 165, 14))
    cal = DriftCalibrator(config())
    result = cal.measure(CameraFrame(im, 1, 1, (20, 380), False), slot)
    assert abs(result.yaw_delta_deg) < 0.5
    assert result.drifted is False


def test_light_frame_dark_panel_android_whack_and_canvas(slot):
    truth = rotated(slot, dx=0.0, dy=0.0, yaw=0.0)
    im = np.full((1200, 1200, 3), 38, np.uint8)
    px = np.rint(truth * 3).astype(np.int32)
    # Light cream outer frame (e.g. Android playground/whack or canvas)
    cv2.fillConvexPoly(im, px, (235, 243, 245))

    def poly(u0, v0, u1, v1):
        pts = []
        for u, v in ((u0, v0), (u1, v0), (u1, v1), (u0, v1)):
            top = truth[0] * (1 - u) + truth[1] * u
            bot = truth[3] * (1 - u) + truth[2] * u
            pts.append(top * (1 - v) + bot * v)
        return np.rint(np.asarray(pts) * 3).astype(np.int32)

    # Large dark arcade / canvas interior covering ~55% of screen height with bright UI targets
    cv2.fillConvexPoly(im, poly(0.06, 0.25, 0.94, 0.80), (47, 34, 34))
    cv2.fillConvexPoly(im, poly(0.14, 0.31, 0.36, 0.41), (175, 219, 82))
    cv2.fillConvexPoly(im, poly(0.64, 0.42, 0.86, 0.52), (63, 211, 255))
    cv2.fillConvexPoly(im, poly(0.64, 0.55, 0.86, 0.65), (76, 73, 255))
    cal = DriftCalibrator(config())
    result = cal.measure(CameraFrame(im, 1, 1, (20, 380), False), slot)
    assert abs(result.yaw_delta_deg) < 0.5
    assert result.drifted is False

    # Pure dark empty slot must still be rejected
    dark = np.full((1200, 1200, 3), 38, np.uint8)
    cv2.fillConvexPoly(dark, px, (47, 34, 34))
    with pytest.raises(UnsafeCalibration):
        cal.measure(CameraFrame(dark, 2, 2, (20, 380), False), slot)
