import numpy as np

from weaver.config import WeaverConfig, load_config
from weaver.models import CalibrationPoints, CameraFrame, Slot
from weaver.vision.geometry import rectangle
from weaver.vision.sentry import SentryWatcher


def test_beam_and_cadence(slot):
    watcher = SentryWatcher(WeaverConfig())

    def diff(t, y, value):
        image = np.zeros((400, 400, 3), np.uint8)
        image[20:181, 20:93] = value
        image[max(y - 15, 0) : y + 15] = 80
        return watcher.update(CameraFrame(image, t, t, (320, y), False), [slot], np.eye(3))

    assert diff(0, 300, 255) == {}
    assert diff(100, 320, 0) == {}
    assert diff(500, 100, 0) == {}
    assert diff(1000, 195, 0) == {}
    assert diff(1500, 230, 255) == {}
    assert diff(2000, 270, 80)["phone_01"] > 170


async def test_beam_projection_and_watch(slot):
    watcher = SentryWatcher(WeaverConfig(beam_projection=(1, -55)))
    im = np.zeros((400, 400, 3), np.uint8)
    assert watcher.occluded(CameraFrame(im, 1, 1, (200, 225), False), slot)
    watcher.update(CameraFrame(im, 2, 2, (200, 300), False), [slot], np.eye(3))

    class Cameras:
        async def wait(self, *args):
            return CameraFrame(im + 50, 3, 502, (200, 300), False)

    stream = watcher.watch(Cameras(), None, [slot], np.eye(3), "t")
    assert (await anext(stream))[slot.slot_id] == 50
    await stream.aclose()


def test_v2_hand_camera_3d_occlusion_and_outer_park_only():
    specs = [
        ("phone_01", (1206, 2622), (5.44, 25.84, 74.06, 172.56)),
        ("phone_02", (720, 1600), (110.6, 9.2, 181.9, 166.2)),
        ("phone_03", (1200, 2670), (213.38, 23.08, 281.82, 172.62)),
        ("phone_04", (720, 1280), (319.0, 49.0, 381.0, 160.0)),
        ("phone_05", (1200, 2670), (5.38, 247.08, 73.82, 396.62)),
        ("phone_06", (720, 1280), (111.0, 273.0, 173.0, 384.0)),
        ("phone_07", (1206, 2622), (213.44, 249.84, 282.06, 396.56)),
        ("phone_08", (720, 1600), (318.6, 233.2, 389.9, 390.2)),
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
        for sid, res, (x0, y0, x1, y1) in specs
    ]
    by_id = {s.slot_id: s for s in slots}
    cfg = load_config(preset="virtual")
    watcher = SentryWatcher(cfg)

    # 复现的两处失败停靠点必须被正确拦截，且默认 (0, 0) 对全部 8 槽零遮挡。
    assert watcher.occluded_at((210.6, 0.0), by_id["phone_03"]) is True
    assert watcher.occluded_at((210.75, 220.0), by_id["phone_07"]) is True
    assert watcher.occluded_at((210.6, 0.0), by_id["phone_02"]) is True
    assert watcher.occluded_at((0.0, 70.0), by_id["phone_01"]) is True
    assert all(not watcher.occluded_at((0.0, 0.0), s) for s in slots)

    probes = [(210.6, 77.8), (210.75, 303.2), (313.0, 84.5), (2.75, 79.2)]
    for s in slots:
        for near in probes:
            for origin in probes:
                pt_single = watcher.park_point([s], near_mm=near, from_mm=origin)
                pt_all = watcher.park_point(slots, near_mm=near, from_mm=origin)
                assert pt_all == (0.0, 0.0)
                assert pt_single[0] in (0.0, cfg.workspace_mm[0]) and pt_single[1] == 0.0
                assert not watcher.occluded_at(pt_single, s)
                assert all(not watcher.occluded_at(pt_all, other) for other in slots)
