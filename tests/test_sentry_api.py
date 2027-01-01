import asyncio
import json

import cv2
import httpx
import numpy as np
import pytest
from test_admin_api import BASE, SINGLE
from test_admin_api import admin as admin
from test_drift_calibrator_synthetic import rotated
from test_phase2_multi_slot_e2e_mock import KEYS, serve, wait
from test_phase2_multi_slot_e2e_mock import matrix as matrix

from weaver.clients.camera import now_ms
from weaver.clients.gateway import Alarm, Busy
from weaver.models import Camera, CameraFrame, SlotSnapshot
from weaver.runtime.events import EventHub
from weaver.storage.store import StateStore

SENTRY = BASE + "/sentry"
CROP = SINGLE + "/sentry-crop.jpg"


async def test_frame_projection_crop_and_diff(admin, slot):
    c, rt = admin
    assert not (await c.get(SENTRY + "/state")).json()["online"]
    for path in [
        SENTRY + "/frame.jpg",
        CROP,
        BASE + "2/sentry/state",
        SINGLE + "2/sentry-crop.jpg",
    ]:
        assert (await c.get(path)).status_code == 404
    image = np.zeros((800, 800, 3), np.uint8)
    image[40:361, 40:185] = (100, 20, 210)
    jpeg = cv2.imencode(".jpg", image)[1].tobytes()
    ts = now_ms() - 1200
    first = CameraFrame(image, 11, ts, (200, 350), False, jpeg)
    h = np.diag((0.5, 0.5, 1))
    rt.cfg.beam_projection = (1, -50)
    stream = rt.hub.stream(None, rt.snapshot)
    assert '"sentry"' in await anext(stream)
    rt.watcher.update(first, [slot], h)
    message = await anext(stream)
    assert message.startswith("event: sentry.updated") and len(message) < 1400
    state = (await c.get(SENTRY + "/state")).json()
    assert json.loads(message.split("data: ")[1])["payload"] == state
    assert state["online"] and state["gantry_px"] == [400, 700]
    assert state["beam"]["quad_mm"] == [[0, 280], [400, 280], [400, 345], [0, 345]]
    assert state["beam"]["quad_px"][1] == [800, 560]
    entry = state["slots"][0]
    assert entry["quad_px"] == [[40, 40], [184, 40], [184, 360], [40, 360]]
    assert not entry["occluded"] and not entry["changed"]
    assert entry["state"] == "IDLE" and entry["delta_mm"] is None
    for path in [SENTRY + "/frame.jpg", CROP]:
        response = await c.get(path)
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-loom-frame-id"] == "11"
        assert response.headers["content-type"] == "image/jpeg"
        if path == CROP:
            crop = cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR)
            assert crop.shape == (533, 240, 3)
            assert np.allclose(crop[100, 100], [100, 20, 210], atol=4)
        else:
            assert response.content == jpeg
    second = CameraFrame(image * 0, 12, ts + 500, (100, 150), False)
    third = CameraFrame(image * 0, 13, ts + 1000, (200, 350), False)
    rt.watcher.update(second, [slot], h)
    assert rt.sentry.state()["slots"][0]["occluded"]
    assert rt.watcher.update(third, [slot], h)[slot.slot_id] > 70
    entry = rt.sentry.state()["slots"][0]
    assert entry["changed"] and entry["diff_score"] > 70 and rt.sentry.state()["fps"] == 2
    assert (await c.get(SENTRY + "/frame.jpg?frame_id=11")).content == jpeg
    assert (await c.get(CROP + "?frame_id=999")).status_code == 404
    rt.watcher.update(first, [slot], h)
    assert rt.sentry.state()["frame_id"] == 13
    rt.watcher.update(CameraFrame(image, 14, ts + 1100, (0, 0), False), [slot], None)
    assert (await c.get(CROP)).status_code == 404
    await stream.aclose()


async def test_slow_sentry_viewer_keeps_alarm():
    hub = EventHub("rack", capacity=1)
    stream = hub.stream(None, dict)
    await anext(stream)
    hub.emit("alarm.triggered", None, {"reason": "stop"})
    hub.emit("sentry.updated", None, {"frame_id": 1})
    assert "alarm.triggered" in await anext(stream)
    assert hub.listeners
    await stream.aclose()


async def test_passive_camera_and_atomic_sweep(matrix):
    matrix.gantry = (100, 95)
    matrix.physical[KEYS[-1]] = rotated(matrix.matrix[KEYS[-1]], dx=3, dy=0, yaw=1)
    db = StateStore(matrix.cfg.storage.path)
    await db.open()
    await db.save_rack("rack_01", True, "CLOSED")
    for key in KEYS:
        await db.save_slot("rack_01", SlotSnapshot(slot_id=key, paused=True))
    await db.close()
    async with serve(matrix.cfg) as (rt, c):
        await wait(lambda: rt.sentry.state()["fps"] > 0)
        before = (await c.get(SENTRY + "/state")).json()
        assert sum(s["occluded"] for s in before["slots"]) == 4
        assert not matrix.writes
        assert (await c.post(SENTRY + "/sweep")).status_code == 409
        await c.post(BASE + "/resume")
        async with rt.arb.lock:
            request = asyncio.create_task(c.post(SENTRY + "/sweep"))
            await wait(lambda: bool(rt.arb.gate.waiters))
            assert not request.done() and not matrix.calls
        result = await request
        assert result.status_code == 200, result.text
        state = result.json()
        assert state["frame_id"] > before["frame_id"] and state["gantry_mm"] == [0, 0]
        assert matrix.calls == [{"type": "move", "target_mm": [0, 0]}]
        assert not matrix.patches and not matrix.collisions
        assert len(state["slots"]) == len(rt.watcher.previous) == 8
        assert all(not s["occluded"] and len(s["quad_px"]) == 4 for s in state["slots"])
        assert all(s["delta_mm"] is not None and not s["changed"] for s in state["slots"])
        assert state["slots"][-1]["drift"]
        assert state["slots"][-1]["delta_mm"] == pytest.approx(3, abs=0.5)
        events = await rt.store.events(state["trace_id"])
        assert events[0]["payload"]["priority"] == "HIGH"
        assert events[-1]["event"] == "sentry.swept"


async def test_sweep_rechecks_inhibition_inside_window(admin):
    c, rt = admin
    async with rt.arb.lock:
        request = asyncio.create_task(c.post(SENTRY + "/sweep"))
        await wait(lambda: bool(rt.arb.gate.waiters))
        rt.breaker.paused = True
    assert (await request).status_code == 409
    assert not rt.current


async def test_mount_and_sweep_exclude_each_other(admin, monkeypatch):
    c, rt = admin
    rt.switching.add("phone_01")
    assert (await c.post(SENTRY + "/sweep")).status_code == 409
    rt.switching.clear()
    release = asyncio.Event()

    async def busy(trace):
        await release.wait()
        return {"state": "busy"}

    monkeypatch.setattr(rt.gw, "status", busy)
    request = asyncio.create_task(c.post(SENTRY + "/sweep"))
    await wait(lambda: rt.current)
    try:
        assert (await c.delete(SINGLE + "/mount-cloth")).status_code == 409
    finally:
        release.set()
    assert (await request).status_code == 409


async def test_unmapped_sweep_skips_placeholder_without_inventing_projection(
    admin, slot, monkeypatch
):
    c, rt = admin
    jpeg = cv2.imencode(".jpg", np.zeros((400, 400, 3), np.uint8))[1].tobytes()
    captured = []

    async def handler(request):
        captured.append(request.headers["X-Loom-Trace-Id"])
        if len(captured) == 1:
            return httpx.Response(200, headers={"X-Loom-Frame-Placeholder": "1"})
        return httpx.Response(
            200,
            content=jpeg,
            headers={
                "X-Loom-Timestamp-Ms": str(now_ms()),
                "X-Loom-Frame-Id": "42",
                "X-Loom-Gantry-Pos": "0,0,0",
            },
        )

    async def status(trace):
        return {"state": "idle", "z_is_down": False}

    async def slots(trace):
        return {slot.slot_id: slot}

    async def action(trace, intent):
        return {"execution": {"final_gantry_mm": intent.target_mm, "z_is_down": False}}

    async def cameras(trace):
        return {
            "overhead_sentry": Camera(
                cam_id="c",
                role="overhead_sentry",
                resolution=(400, 400),
                snapshot_url="http://camera/sentry.jpg",
                mjpeg_url="unused",
            )
        }

    monkeypatch.setattr(rt.gw, "status", status)
    monkeypatch.setattr(rt.gw, "slots", slots)
    monkeypatch.setattr(rt.gw, "action", action)
    monkeypatch.setattr(rt.gw, "cameras", cameras)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        rt.sentry.camera.http = http
        assert (await c.post(SENTRY + "/sweep")).status_code == 409
    assert len(captured) == 2 and captured[0] == captured[1]
    state = (await c.get(SENTRY + "/state")).json()
    assert state["frame_id"] == 42 and state["slots"][0]["quad_px"] == []
    assert (await c.get(SENTRY + "/frame.jpg")).content == jpeg
    assert not rt.watcher.previous and not rt.watcher.readings


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (Alarm("RACK_ALARMED", "t", "stop"), 409),
        (Busy("RACK_BUSY", "t", "busy"), 409),
        (httpx.ConnectError("offline"), 502),
        (TimeoutError(), 504),
    ],
)
async def test_sweep_releases_window_on_error(admin, monkeypatch, exc, code):
    c, rt = admin

    async def status(trace):
        raise exc

    monkeypatch.setattr(rt.gw, "status", status)
    assert (await c.post(SENTRY + "/sweep")).status_code == code
    assert not rt.current and not rt.arb.lock.locked()
    assert rt.arb.frozen == isinstance(exc, Alarm)


async def test_mjpeg_stream_and_crop_endpoints(admin, slot):
    import httpx

    from weaver.api.sentry import _pack_mjpeg, iter_mjpeg_frames

    c, rt = admin
    rt.connected = False
    rt.sentry.mjpeg_url = None
    assert (await c.get(SENTRY + "/stream.mjpg")).status_code == 404
    assert (await c.get(CROP.replace("sentry-crop.jpg", "stream.mjpg"))).status_code == 404
    assert (await c.get(SINGLE + "2/stream.mjpg")).status_code == 404

    jpeg1 = cv2.imencode(".jpg", np.full((120, 160, 3), 200, np.uint8))[1].tobytes()
    jpeg2 = cv2.imencode(".jpg", np.full((120, 160, 3), 80, np.uint8))[1].tobytes()
    payload = _pack_mjpeg(jpeg1) + _pack_mjpeg(jpeg2)

    async def handle(request):
        return httpx.Response(200, content=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        frames = [f async for f in iter_mjpeg_frames(http, "http://camera/stream.mjpg")]
    assert frames == [jpeg1, jpeg2]


def test_video_ws_status_frames_and_invalid_target(slot, tmp_path):
    from fastapi import WebSocketDisconnect
    from fastapi.testclient import TestClient

    from weaver.api.app import create_app
    from weaver.config import WeaverConfig
    from weaver.models import SlotSnapshot
    from weaver.runtime.orchestrator import MultiSlotOrchestrator
    from weaver.runtime.sentry import Panorama
    from weaver.scheduler.fsm import SlotStateMachine

    cfg = WeaverConfig(storage={"path": tmp_path / "ws.db"})
    rt = MultiSlotOrchestrator(cfg)
    rt.slots["phone_01"] = SlotStateMachine(SlotSnapshot(slot_id="phone_01"), 3)
    app = create_app(cfg, rt)

    jpeg = cv2.imencode(".jpg", np.full((180, 180, 3), 210, np.uint8))[1].tobytes()
    with TestClient(app) as client:
        # Invalid slot closes with 1008
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/api/v1/racks/rack_01/video/ws?source=slot&slot_id=bad"):
                pass

        # Valid sentry WS receives initial connecting status and cached frame
        rt.sentry.views.append(
            Panorama(
                1,
                now_ms(),
                jpeg,
                {
                    "width": 180,
                    "height": 180,
                    "slots": [{"slot_id": "phone_01", "quad_px": [[0, 0], [100, 0], [100, 180], [0, 180]]}],
                },
                {"phone_01": (1080, 2400)},
            )
        )
        with client.websocket_connect("/api/v1/racks/rack_01/video/ws?source=sentry") as ws:
            msg = ws.receive_json()
            assert msg["type"] == "status" and msg["state"] == "connecting"
            frame_bytes = ws.receive_bytes()
            assert frame_bytes.startswith(b"\xff\xd8")

        with client.websocket_connect("/api/v1/racks/rack_01/video/ws?source=slot&slot_id=phone_01") as ws:
            msg = ws.receive_json()
            assert msg["type"] == "status"
            crop_bytes = ws.receive_bytes()
            assert crop_bytes.startswith(b"\xff\xd8")

        with client.websocket_connect("/api/v1/racks/rack_01/video/ws?source=hand") as ws:
            msg = ws.receive_json()
            assert msg["type"] == "status" and msg["state"] == "connecting"
