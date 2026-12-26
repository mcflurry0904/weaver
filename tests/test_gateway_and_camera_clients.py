import asyncio
import json

import cv2
import httpx
import numpy as np
import pytest
from websockets.asyncio.server import serve

from weaver.clients.camera import CameraClient, now_ms
from weaver.clients.gateway import Alarm, Busy, GatewayClient, GatewayError
from weaver.config import WeaverConfig
from weaver.models import Camera, Move, Options, Swipe, Tap


async def test_rest():
    bodies = []

    def handle(req):
        assert req.headers["X-Loom-Trace-Id"] == "t"
        assert req.url.path.startswith("/api/v1/racks/rack_01/")
        bodies.append(json.loads(req.content))
        return httpx.Response(
            200,
            json=dict(
                trace_id="t", status="completed", dry_run=False, execution={"z_is_down": False}
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        gw = GatewayClient(WeaverConfig(), http)
        await gw.action("t", Move(target_mm=(2, 3)))
        await gw.action("t", Tap(phone_id="a", pixel_xy=(1, 2)), Options(seed=1))
        await gw.action("t", Swipe(phone_id="a", start_px=(1, 5), end_px=(2, 3)))
        await gw.estop("t", "manual")
        await gw.reset("t", True)
    assert bodies[0]["intent"] == {"type": "move", "target_mm": [2, 3]}
    assert bodies[1]["options"]["seed"] == 1
    assert bodies[2]["intent"]["start_px"] == [1, 5]
    assert bodies[3:] == [{"reason": "manual"}, {"home": True}]


@pytest.mark.parametrize(
    "code,kind", [("RACK_BUSY", Busy), ("RACK_ALARMED", Alarm), ("INVALID_INTENT", GatewayError)]
)
async def test_errors(code, kind):
    def handle(req):
        return httpx.Response(
            409, json={"error": dict(code=code, message="bad", trace_id="t", details={})}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        gw = GatewayClient(WeaverConfig(), http)
        with pytest.raises(kind):
            await gw.status("t")
        assert gw.stopped.is_set() == (kind == Alarm)


async def test_ws():
    async def handler(socket):
        assert socket.request.path == "/ws/v1/racks/rack_01/events"
        assert socket.request.headers["X-Loom-Trace-Id"] == "t"
        for kind in ("action.completed", "hardware.alarm"):
            await socket.send(
                json.dumps(
                    dict(
                        type=kind,
                        event_id="evt_1",
                        ts_ms=1,
                        rack_id="rack_01",
                        trace_id="external",
                        payload={},
                    )
                )
            )

    async with serve(handler, "127.0.0.1", 0) as server, httpx.AsyncClient() as http:
        gw = GatewayClient(
            WeaverConfig(gateway_url=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"), http
        )
        with pytest.raises(Alarm, match="external"):
            async with gw.monitor("t"):
                await asyncio.wait_for(gw.stopped.wait(), 2)
                await gw.action("t", Move(target_mm=(0, 0)))


async def test_fresh(monkeypatch):
    camera = Camera(
        cam_id="hand",
        role="eye_in_hand",
        resolution=(20, 10),
        snapshot_url="http://camera/snapshot.jpg",
        mjpeg_url="unused",
    )
    jpeg = cv2.imencode(".jpg", np.zeros((10, 20, 3), np.uint8))[1].tobytes()
    cutoff = now_ms() - 50
    monkeypatch.setattr("weaver.clients.camera.now_ms", lambda: cutoff + 50)
    frames = iter(
        [(0, 1, 1), (1, cutoff, 0), (2, cutoff + 1, 0), (2, cutoff + 2, 0), (3, cutoff + 3, 0)]
    )

    def handle(req):
        assert str(req.url) == camera.snapshot_url
        fid, ts, p = next(frames, (0, 0, 1))
        return httpx.Response(
            200,
            content=jpeg,
            headers={
                "X-Loom-Frame-Id": str(fid),
                "X-Loom-Timestamp-Ms": str(ts),
                "X-Loom-Frame-Placeholder": str(p),
                "X-Loom-Gantry-Pos": "1.200,4.100,0",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = CameraClient(WeaverConfig(poll_ms=1, frame_timeout_s=3), http)
        frame = await client.wait(camera, cutoff, "t")
        assert frame.frame_id == 2 and frame.gantry_mm == (1.2, 4.1)
        assert (await client.wait(camera, cutoff, "t")).frame_id == 3
        client.config.frame_timeout_s = 0.05
        with pytest.raises(TimeoutError):
            await client.wait(camera, cutoff, "t")


async def test_camera_clock_skew_and_fid_reset(monkeypatch):
    camera = Camera(
        cam_id="hand",
        role="eye_in_hand",
        resolution=(20, 10),
        snapshot_url="http://camera/snapshot.jpg",
        mjpeg_url="unused",
    )
    jpeg = cv2.imencode(".jpg", np.zeros((10, 20, 3), np.uint8))[1].tobytes()
    base = 1_000_000
    monkeypatch.setattr("weaver.clients.camera.now_ms", lambda: base)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                content=jpeg,
                headers={
                    "X-Loom-Frame-Id": "1",
                    "X-Loom-Timestamp-Ms": str(base + 15),
                    "X-Loom-Frame-Placeholder": "0",
                    "X-Loom-Gantry-Pos": "10,20,0",
                },
            )
        )
    ) as http:
        client = CameraClient(WeaverConfig(poll_ms=1, frame_timeout_s=1), http)
        assert client.fresh(base + 20)
        assert not client.fresh(base + 80)
        # 前端刷新后 fid 重置为 1，只要 ts > after_ms 且新鲜仍可放行。
        client.last[camera.snapshot_url] = (base - 100, 99)
        frame = await client.wait(camera, base - 10, "t")
        assert frame.frame_id == 1
