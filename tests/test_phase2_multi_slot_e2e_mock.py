"""One continuous rack with real HTTP/WS, JPEG frames and a local ASGI manager."""

import asyncio
import json
import math
from contextlib import asynccontextmanager
from itertools import groupby

import cv2
import httpx
import numpy as np
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from test_analyzer_and_policies import feed, grid
from test_drift_calibrator_synthetic import config, rotated, table
from test_runner_e2e_mock import Rack

from weaver.api.app import create_app
from weaver.clients.camera import now_ms
from weaver.models import Slot
from weaver.ops.circuit_breaker import CircuitState
from weaver.runtime.orchestrator import MultiSlotOrchestrator
from weaver.scheduler.arbiter import trace_id
from weaver.storage.store import StateStore

BASE = "/api/v1/racks/rack_01"
KEYS = [f"phone_{i:02}" for i in range(1, 9)]


class Matrix(Rack):
    def __init__(self, slot):
        super().__init__(slot)
        self.matrix = {}
        for index, k in enumerate(KEYS):
            s = slot.model_copy(deep=True)
            s.slot_id = k
            s.calibration_points.physical_mm = tuple(
                (x + 90 * (index % 4), y + 180 * (index // 4))
                for x, y in slot.calibration_points.physical_mm
            )
            self.matrix[k] = s
        self.physical = {
            k: np.array(s.calibration_points.physical_mm) for k, s in self.matrix.items()
        }
        self.power = {k: dict(battery_pct=55, temp_c=32, charging=False) for k in KEYS}
        self.counts = dict.fromkeys(KEYS, 0)
        self.max_charging = self.collisions = self.resets = 0
        self.occupied = self.reset_failure = False
        self.alarmed = False
        self.writes = []

    async def emit(self, kind="power.telemetry"):
        payload = (
            {"slots": self.power}
            if kind == "power.telemetry"
            else {"source": "test", "reason": "fault", "estop_triggered": True}
        )
        await self.ws.send_json(
            dict(
                type=kind,
                payload=payload,
                rack_id="rack_01",
                ts_ms=now_ms(),
                trace_id=trace_id(),
                event_id="e",
            )
        )

    async def rest(self, req):
        path = req.match_info["path"]
        trace = req.headers["X-Loom-Trace-Id"]
        if req.method != "GET":
            self.writes.append(path)

        def ok(**data):
            return web.json_response(dict(trace_id=trace, **data))

        def error(code):
            return web.json_response(
                dict(error=dict(trace_id=trace, code=code, message="fail")), status=409
            )

        if path == "status" and self.alarmed:
            return ok(state="alarm", last_alarm="E_STOP", z_is_down=False)
        if path == "slots":
            return ok(slots=[s.model_dump() for s in self.matrix.values()])
        if path == "power":
            return ok(slots=self.power)
        if path == "estop":
            self.alarmed = True
            return ok(state="alarm", z_is_down=False, last_alarm=(await req.json())["reason"])
        if path == "reset":
            self.resets += 1
            assert await req.json() == {"home": False}
            if self.reset_failure:
                return error("RACK_ALARMED")
            self.alarmed = False
            return ok(state="idle", z_is_down=False)
        if path.startswith("power/"):
            k = path.split("/")[1]
            self.power[k].update(await req.json())
            self.max_charging = max(
                self.max_charging, sum(p["charging"] for p in self.power.values())
            )
            await self.emit()
            return ok(slot_id=k, **self.power[k])
        if path.startswith("slots/"):
            k = path.split("/")[1]
            self.patches.append(k)
            self.matrix[k] = Slot.model_validate(self.matrix[k].model_dump() | await req.json())
            return ok(slot=self.matrix[k].model_dump())
        if path != "actions":
            return await super().rest(req)
        if self.occupied:
            self.collisions += 1
            return error("RACK_BUSY")
        if self.alarmed:
            return error("RACK_ALARMED")
        self.occupied = True
        try:
            await asyncio.sleep(0.012)
            intent = (await req.json())["intent"]
            self.calls.append(intent)
            if intent["type"] == "move":
                self.gantry = intent["target_mm"]
            else:
                k = intent["phone_id"]
                assert intent["type"] == ("swipe" if k in KEYS[1::2] else "tap")
                if math.dist(self.gantry, self.physical[k].mean(axis=0)) < 1:
                    self.counts[k] += 1
            return ok(
                status="completed",
                dry_run=False,
                execution=dict(z_is_down=False, final_gantry_mm=self.gantry),
            )
        finally:
            self.occupied = False

    def sentry_image(self):
        return table(*self.physical.values()).image

    def hand_image(self, k):
        n = self.counts[k]
        return feed(240 * n) if k in KEYS[1::2] else grid(taps=n)

    async def snapshot(self, req):
        await asyncio.sleep(0.003)
        self.frame_id += 1
        x, y = self.gantry
        if req.match_info["name"] == "sentry":
            image = self.sentry_image()
        else:
            k = min(
                self.matrix, key=lambda k: math.dist(self.physical[k].mean(axis=0), self.gantry)
            )
            image = self.hand_image(k)
        return web.Response(
            body=cv2.imencode(".jpg", image)[1].tobytes(),
            content_type="image/jpeg",
            headers={
                "X-Loom-Frame-Id": str(self.frame_id),
                "X-Loom-Timestamp-Ms": str(now_ms()),
                "X-Loom-Gantry-Pos": f"{x},{y},0",
            },
        )


async def wait(predicate):
    async with asyncio.timeout(25):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.fixture
async def matrix(slot, tmp_path):
    m = Matrix(slot)
    app = web.Application()
    app.router.add_get("/ws/v1/racks/rack_01/events", m.events)
    app.router.add_route("*", BASE + "/{path:.*}", m.rest)
    app.router.add_get("/api/cameras/{name}/snapshot.jpg", m.snapshot)
    async with TestServer(app) as server:
        m.cfg = config(
            gateway_url=str(server.make_url("/")).rstrip("/"),
            artifacts=tmp_path,
            storage={"path": tmp_path / "test.db"},
            scheduler=dict(
                seed=42,
                policies=dict.fromkeys(KEYS[1::2], "feed_scroll"),
                switch_floor_ms=2,
                jitter_ms=6,
                rapid_mm_s=100000,
                cooldown_ms=100,
                intra_burst_median_ms=0,
            ),
            circuit_breaker=dict(backoff_ms=10, reconnect_ms=20),
            settle_ms=2,
            poll_ms=2,
        )
        yield m


@asynccontextmanager
async def serve(cfg):
    rt = MultiSlotOrchestrator(cfg)
    app = create_app(cfg, rt)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8790"
        ) as api,
    ):
        yield rt, api


@pytest.mark.parametrize("saved", [CircuitState.CIRCUIT_OPEN, "OPEN"])
@pytest.mark.parametrize("alarmed", [False, True])
async def test_cold_start_with_open_breaker(matrix, saved, alarmed):
    cfg = matrix.cfg
    cfg.scheduler.autostart = True
    store = StateStore(cfg.storage.path)
    await store.open()
    try:
        await store.save_rack(cfg.rack_id, False, saved)
    finally:
        await store.close()

    matrix.alarmed = alarmed
    async with serve(cfg) as (rt, api):
        await wait(lambda: rt.connected)
        # 让电量检查通过，确认阻止调度的是熔断锁。
        matrix.power[KEYS[0]]["battery_pct"] = 10
        await matrix.emit()
        await wait(lambda: rt.power_checked)
        await asyncio.sleep(0.12)

        response = await api.get("/health")
        assert response.status_code == 200
        health = response.json()
        assert health["healthy"] is True and health["breaker"] == "OPEN"
        assert health["connected"] is True and health["fatal"] is False
        assert (await api.get("/")).status_code == 200
        assert await rt.store.rack(rt.rack) == (False, saved)
        assert rt.breaker.state == CircuitState.CIRCUIT_OPEN
        assert not rt.ready and rt.arb.frozen and rt.gw.stopped.is_set()
        assert not rt.arb.queue and rt.current is None
        assert (await api.post(BASE + "/slots/phone_01/tasks", json={})).status_code == 409
        assert matrix.writes == []

        result = await api.post(BASE + "/reset-breaker", json={"reset": True})
        assert result.json()["breaker"] == "CLOSED" and matrix.resets == 1
        await wait(lambda: matrix.calls)


async def test_matrix(matrix):
    matrix.cfg.scheduler.autostart = True
    async with serve(matrix.cfg) as (rt, api):
        await exercise(matrix, rt, api)


async def exercise(m, rt, api):
    await wait(lambda: rt.current and m.occupied)
    console = await api.get("/")
    assert console.status_code == 200 and "槽位监控" in console.text
    first = rt.current
    k = next(k for k in KEYS[::2] if k != first.slot_id)
    m.physical[k] = rotated(m.matrix[k])
    high = (await api.post(BASE + "/slots/" + k + "/tasks", json={"kind": "run_once"})).json()[
        "trace_id"
    ]
    await wait(lambda: m.patches and rt.slots[k].data.completed)
    assert m.patches == [k] and not rt.slots[k].data.drift
    assert (
        max(np.linalg.norm(m.physical[k] - m.matrix[k].calibration_points.physical_mm, axis=1)) < 1
    )
    for key, pct in zip(KEYS[:3], [30, 20, 12], strict=True):
        m.power[key]["battery_pct"] = pct
    a, b, c = KEYS[:3]
    await m.emit()
    await wait(lambda: m.power[c]["charging"] and m.power[b]["charging"])
    m.power[c]["battery_pct"] = 79
    await m.emit()
    await wait(lambda: rt.slots[c].data.battery_pct == 79)
    assert m.power[c]["charging"] and not m.power[a]["charging"]
    m.power[c]["battery_pct"] = 80
    await m.emit()
    await wait(lambda: m.power[a]["charging"] and not m.power[c]["charging"])
    m.power[b]["temp_c"] = 42
    await m.emit()
    await wait(lambda: rt.slots[b].data.hot and not m.power[b]["charging"])
    assert (await api.get(BASE + "/slots/" + b)).json()["state"] == "THERMAL_THROTTLE"
    m.power[b]["temp_c"] = 37
    await m.emit()
    await wait(lambda: rt.slots[b].data.temp_c == 37)
    assert rt.slots[b].data.hot and not m.power[b]["charging"]
    m.power[b]["temp_c"] = 36
    await m.emit()
    await wait(lambda: not rt.slots[b].blocked and m.power[b]["charging"])
    await wait(lambda: all(f.data.completed for f in rt.slots.values()) and rt.scheduler.turn >= 24)
    await api.post(BASE + "/pause")
    await wait(lambda: rt.current is None)
    assert len((await api.get(BASE + "/slots")).json()) == 8
    overlay = await api.get("/api/v1/slots/" + k + "/latest-overlay.png")
    assert overlay.headers["content-type"] == "image/png"
    assert overlay.content.startswith(b"\x89PNG")
    info = (await api.get("/api/v1/traces/" + high)).json()["events"]
    assert any(e["event"] == "drift" for e in info)
    dispatch = [
        e
        for t in await rt.store.traces(500)
        for e in await rt.store.events(t["trace_id"])
        if e["event"] == "dispatch"
    ]
    dispatch.sort(key=lambda e: e["id"])
    assert dispatch[1]["trace_id"] == high and dispatch[1]["payload"]["preempt"]
    assert any(e["payload"]["source"] == "retry" for e in dispatch)
    peak = max(len(e["payload"]["active"]) for e in dispatch)
    normal = [e["slot_id"] for e in dispatch if e["payload"]["priority"] == "NORMAL"]
    bursts = [len(list(g)) for _, g in groupby(normal)]
    assert 2 <= peak <= 3 and 4 <= max(bursts) <= 7 and m.max_charging == 2 and not m.collisions
    assert {i["type"] for i in m.calls} >= {"tap", "swipe"}
    drift_error = float(
        max(np.linalg.norm(m.physical[k] - m.matrix[k].calibration_points.physical_mm, axis=1))
    )
    assert drift_error < 1
    old = m.ws
    await old.close()
    await wait(lambda: m.ws != old and rt.connected)
    await m.emit("hardware.alarm")
    await wait(lambda: m.resets == 1 and not rt.arb.frozen)
    m.reset_failure = True
    await api.post(BASE + "/resume")
    await wait(lambda: m.occupied)
    await m.emit("hardware.alarm")
    await wait(lambda: rt.breaker.state == "CIRCUIT_OPEN")
    before = len(m.calls)
    await asyncio.sleep(0.12)
    assert before == len(m.calls) and m.resets == 3 and rt.arb.frozen
    automatic_resets = m.resets
    circuit = (await api.get(BASE)).json()["breaker"]
    assert circuit == "CIRCUIT_OPEN"
    health = (await api.get("/health")).json()
    assert health["healthy"] is True and health["breaker"] == "OPEN"
    assert (await api.post(BASE + "/slots/" + a + "/tasks", json={})).status_code == 409
    m.reset_failure = False
    await api.post(BASE + "/pause")
    assert (await api.post(BASE + "/reset-breaker", json={"reset": True})).json()[
        "breaker"
    ] == "CLOSED"
    print(
        json.dumps(
            dict(
                peak=peak,
                web=console.status_code,
                preempt=dispatch[1]["payload"]["preempt"],
                drift_max_mm=drift_error,
                charge_sequence_pct=[30, 79, 80],
                thermal_sequence_c=[42, 37, 36],
                reconnect=m.ws != old,
                automatic_resets=automatic_resets,
                circuit_after_failures=circuit,
                released=rt.breaker.state,
                overlay=overlay.headers["content-type"],
                switches_ms=[
                    e["payload"]["switch_ms"] for e in dispatch if e["payload"]["switch_ms"] > 0
                ],
                normal=len(normal),
                bursts=bursts,
                high_wait_ms=dispatch[1]["payload"]["wait_ms"],
                collisions=m.collisions,
                patches=m.patches,
                max_charging=m.max_charging,
                resets=m.resets,
                completed={k: f.data.completed for k, f in rt.slots.items()},
            )
        )
    )
