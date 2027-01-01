import asyncio
import json

import httpx
import numpy as np
import pytest
from test_admin_api import BASE, SINGLE
from test_admin_api import admin as admin
from test_macros import cabinet as cabinet
from test_macros import tick
from test_runner_e2e_mock import rack as rack

from weaver.api.app import create_app
from weaver.clients.gateway import Event
from weaver.config import WeaverConfig
from weaver.models import PowerReading
from weaver.runtime.events import EventHub
from weaver.scheduler.arbiter import Work, trace_id
from weaver.vision.calibrator import DriftCalibrator

API = "/api/v1"
MAC = API + "/macros"


@pytest.fixture
async def connected(cabinet):
    rt, _, _ = cabinet
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(rt.cfg, rt)), base_url="http://test"
    ) as client:
        yield client, rt


async def test_commands(connected):
    c, rt = connected
    assert (await c.get(MAC + "/catalog")).json()
    assert len((await c.get(MAC + "/catalog")).json()) == 3
    assert (await c.get(MAC + "/catalog?target_kind=magic_cloth")).json() == []
    assert (await c.post(MAC + "/parse", json={"text": "???"})).status_code in (404, 405)
    assert (await c.get(MAC + "/unknown")).status_code == 404
    profile = dict(
        display_label="巡航测试", control_mode="macro", default_execution_mode="step_by_step"
    )
    rt.slots["phone_01"].active = True
    assert (await c.patch(SINGLE + "/profile", json=profile)).json()["control_mode"] == "macro"
    rt.scheduler.refill(0)
    assert not rt.slots["phone_01"].active
    assert (await rt.store.slots(rt.rack))["phone_01"].display_label == "巡航测试"
    rt._schedule()
    assert not rt.arb.ready
    goal = {"skill": "target_burst", "params": {"count": 3}}
    assert not rt.macros.queue
    assert (
        await c.post(SINGLE + "/macros", json={"skill": "feed_browse_engage"})
    ).status_code == 422
    ids = [(await c.post(SINGLE + "/macros", json=goal)).json()["run_id"] for _ in range(3)]
    ids.reverse()
    assert (await c.post(BASE + "/macros/reorder", json={"run_ids": ids})).json()[0][
        "run_id"
    ] == ids[0]
    assert (
        await c.patch(SINGLE + "/profile", json={"cartridge_id": "feed_scroll"})
    ).status_code == 409
    assert (await c.get(BASE + "/macros")).json()[1]["source"] == "macro_manual"
    path = MAC + "/" + ids[0]
    assert (await c.post(path + "/approve")).status_code == 409
    stream = rt.hub.stream("phone_01", rt.snapshot)
    await anext(stream)
    await tick(rt)
    async with asyncio.timeout(2):
        while not (await anext(stream)).startswith("event: hitl.pending"):
            pass
    assert (await c.post(path + "/replan")).json()["status"] == "QUEUED"
    await tick(rt)
    changed = {"default_execution_mode": "hitl_assisted"}
    assert (await c.patch(SINGLE + "/profile", json=changed)).status_code == 200
    assert all(run.execution_mode == "hitl_assisted" for run in rt.macros.queue.values())
    assert (await rt.store.slots(rt.rack))["phone_01"].default_execution_mode == "hitl_assisted"
    assert (await c.get(path)).json()["status"] == "AWAITING_APPROVAL"
    assert (await c.patch(SINGLE + "/profile", json=profile)).status_code == 200
    assert (await c.post(path + "/approve")).json()["status"] == "APPROVED"
    await tick(rt)
    assert (await c.patch(path + "/mode", json=dict(execution_mode="autonomous"))).json()[
        "completed"
    ] == 1
    await tick(rt)
    await tick(rt)
    assert (await c.get(path)).json()["status"] == "COMPLETED"
    await tick(rt)
    assert (await c.post(MAC + "/" + ids[1] + "/reject")).json()["status"] == "REJECTED"
    assert (await c.post(MAC + "/" + ids[2] + "/cancel")).json()["status"] == "CANCELLED"
    await stream.aclose()
    rt.arb.submit(Work("phone_01"))
    assert (await c.get(BASE + "/macros")).json()[0]["source"] == "scheduler_auto"


async def test_controls_and_audit(admin, monkeypatch):
    c, rt = admin
    caps = (await c.get(API + "/system/capabilities")).json()
    assert caps == {"hardware_estop": True, "sse": True, "video_stream": True}
    assert (await c.post(BASE + "/emergency-purge")).status_code == 404
    assert (await c.get(API + "/brain/models")).json()["configured"] is False
    assert (await c.post(BASE + "/mode", json={"mode": "autopilot"})).status_code == 409
    assert (await c.post(BASE + "/mode", json={"mode": "cruise"})).json()["run_mode"] == "cruise"
    assert (await c.post(BASE + "/mode", json={"mode": "standby"})).json()["run_mode"] == "standby"
    for confirmed in (False, 1, "true", None):
        assert (
            await c.post(BASE + "/estop", json=dict(confirmed=confirmed, reason="test"))
        ).status_code == 422
    calls = []

    async def send(request):
        calls.append((request.url.path, json.loads(request.content) if request.content else None))
        return httpx.Response(
            200,
            json=dict(
                trace_id=request.headers["X-Loom-Trace-Id"],
                state="alarm" if len(calls) == 1 else "idle",
                last_alarm="test",
                z_is_down=False,
                gantry_mm=[12, 45],
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as gw:
        rt.gw.http = gw
        async with rt.arb.lock, rt.breaker.lock, asyncio.timeout(2):
            stop = await c.post(BASE + "/estop", json={"confirmed": True, "reason": "test"})
        assert stop.json()["breaker"] == "CIRCUIT_OPEN" and not rt.ready
        assert calls == [(BASE + "/estop", dict(reason="test"))]
        assert (await rt.store.rack(rt.rack))[1] == "CIRCUIT_OPEN"
        assert (
            await c.post(SINGLE + "/macros", json=dict(skill="target_burst"))
        ).status_code == 409
        assert (await c.post(BASE + "/reset-breaker", json={"reset": True})).json()["ready"]
        assert calls[1] == (BASE + "/reset", {"home": False})
        assert (
            await c.post(BASE + "/estop", json={"confirmed": True, "reason": "test"})
        ).status_code == 502
        assert not rt.ready


async def test_removed_routes_and_soft_pause(admin):
    c, rt = admin
    assert (await c.get(API + "/ecosystem/status")).status_code == 404
    assert (await c.post(BASE + "/eval-handoff", json={"enabled": True})).status_code == 404
    assert (await c.post(BASE + "/pause")).json()["paused"]
    assert not rt.ready and (await rt.store.rack(rt.rack))[0]
    assert (await c.post(BASE + "/resume")).json()["ready"]


async def test_visual_history(admin):
    c, rt = admin
    for i in range(5):
        await rt._update_power(
            {"phone_01": PowerReading(battery_pct=50 + i, temp_c=31)}, trace_id()
        )
    assert not (await c.get(SINGLE + "/timeline")).json()
    assert (await c.get(SINGLE + "/telemetry-history")).status_code in (404, 405)
    trace = trace_id()
    for kind, body in [
        ("dispatch", dict(macro_run_id="abc", source="macro_manual")),
        ("intent", dict(intent={"type": "tap"})),
        ("snapshot", dict(stage="before", file="01-before.png")),
        ("snapshot", dict(stage="preview", file="02-preview.png")),
        ("snapshot", dict(stage="after", file="03-after.png")),
        ("snapshot", dict(stage="verification", file="04-verification.png")),
        ("completed", {}),
    ]:
        await rt.store.log(rt.rack, "phone_01", trace, kind, **body)
    item = (await c.get(SINGLE + "/timeline")).json()[0]
    assert (
        item["status"] == "completed"
        and item["before_url"].endswith("before.png")
        and item["after_url"].endswith("03-after.png")
        and item["overlay_url"].endswith("02-preview.png")
        and item["action_type"] == "tap"
    )
    assert (await c.get(BASE + "/swimlane")).json()[0]["macro_run_id"] == "abc"
    for kind, p in [
        ("action.completed", dict(final_gantry_mm=[3, 4], z_is_down=False)),
        ("slot.updated", dict(slot_id="phone_01")),
        ("hardware.alarm", dict(source="manual", reason="test", estop_triggered=True)),
    ]:
        await rt._event(
            Event(event_id="e", trace_id=trace_id(), type=kind, ts_ms=1, rack_id=rt.rack, payload=p)
        )
    assert rt.gantry["x"] == 3 and not rt.ready and not rt.reset_needed.is_set()


async def test_sse_asgi(admin):
    c, rt = admin
    assert (await c.get(API + "/events/stream?rack_id=unknown")).status_code == 404
    messages = []
    receive = asyncio.Queue()
    receive.put_nowait(dict(type="http.request", body=b""))

    async def send(msg):
        messages.append(msg)
        if b"event: snapshot" in msg.get("body", b""):
            rt.hub.emit("slot.updated", "phone_02", {})
            rt.hub.emit("alarm.triggered", None, {"reason": "test"})
        if b"event: alarm.triggered" in msg.get("body", b""):
            receive.put_nowait(dict(type="http.disconnect"))

    scope = dict(
        type="http",
        asgi=dict(version="3.0"),
        method="GET",
        path=API + "/events/stream",
        query_string=b"slot_id=phone_01",
        headers=[],
        scheme="http",
        http_version="1.1",
    )
    async with asyncio.timeout(3):
        await c._transport.app(scope, receive.get, send)
    headers = dict(messages[0]["headers"])
    assert headers[b"x-accel-buffering"] == b"no" and headers[b"cache-control"] == b"no-cache"
    assert headers[b"content-type"].startswith(b"text/event-stream")
    assert b"snapshot" in messages[1]["body"] and b"alarm.triggered" in messages[2]["body"]


async def test_slow_subscriber():
    hub = EventHub("rack", 1)
    it = hub.stream(None, dict, 0.001)
    await anext(it)
    assert (await anext(it)).startswith(":")
    hub.emit("slot.updated", "1", {})
    hub.emit("slot.telemetry", "1", {})
    hub.emit("hitl.pending", "1", {})
    with pytest.raises(StopAsyncIteration):
        await anext(it)
    assert not hub.listeners


async def test_stop_overtakes_recovery_and_freezes_review(connected, monkeypatch):
    from weaver.clients.gateway import Alarm

    c, rt = connected
    run = (await c.post(SINGLE + "/macros", json={"skill": "target_burst"})).json()
    await tick(rt)
    assert rt.macros.get(run["run_id"]).status == "AWAITING_APPROVAL"
    calls = []

    async def stop(trace, reason):
        return {"state": "alarm", "z_is_down": False}

    async def reset(trace, home):
        calls.append(trace)

    monkeypatch.setattr(rt.gw, "estop", stop)
    monkeypatch.setattr(rt.gw, "reset", reset)
    rt.breaker.cfg.max_reset_attempts = 2
    rt.breaker.cfg.backoff_ms = 1
    rt.breaker.freeze(Alarm("RACK_ALARMED", trace_id(), "busy"))
    async with rt.arb.lock:
        recovery = asyncio.create_task(rt.breaker.recover())
        await asyncio.sleep(0)
        response = await c.post(BASE + "/estop", json={"confirmed": True, "reason": "safety"})
        assert response.status_code == 200
    assert not await recovery and not calls
    path = MAC + "/" + run["run_id"]
    for action in ("approve", "reject", "cancel", "replan"):
        assert (await c.post(path + "/" + action)).status_code == 409
    assert (await c.get(path)).json()["status"] == "AWAITING_APPROVAL"


async def test_migration_and_profile_persistence(tmp_path):
    import sqlite3

    from weaver.macros.engine import MacroEngine
    from weaver.macros.models import MacroGoal
    from weaver.storage.store import StateStore

    path = tmp_path / "legacy.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE slots(rack TEXT,slot TEXT,data TEXT NOT NULL,PRIMARY KEY(rack,slot))")
    db.execute(
        "INSERT INTO slots VALUES(?,?,?)", ("a", "k", json.dumps(dict(slot_id="k", completed=8)))
    )
    db.commit()
    db.close()
    store = StateStore(path)
    await store.open()
    try:
        s = (await store.slots("a"))["k"]
        assert s.completed == 8 and s.default_execution_mode == "step_by_step"
        s.default_execution_mode = "hitl_assisted"
        await store.save_slot("a", s)
        m = MacroEngine("a", store)
        r = await m.enqueue(s, MacroGoal(skill="target_burst"))
        assert r.execution_mode == "hitl_assisted"
        await store.close()
        await store.open()
        assert (await store.slots("a"))["k"] == s
        assert await store.macro_runs("a") == [r]
        assert not await store.macro_runs("b", r.run_id)
    finally:
        await store.close()


async def test_only_acknowledged_manual_stop_is_deduplicated(admin, monkeypatch):
    c, rt = admin

    async def stop(trace, reason):
        return {"state": "alarm", "z_is_down": False}

    async def idle(trace):
        return {"state": "idle", "z_is_down": False}

    monkeypatch.setattr(rt.gw, "estop", stop)
    monkeypatch.setattr(rt.gw, "status", idle)
    trace = (await rt.estop("test"))["trace_id"]
    assert (await c.post(BASE + "/reset-breaker")).json()["ready"]
    event = Event(
        event_id="e",
        trace_id=trace,
        type="hardware.alarm",
        rack_id=rt.rack,
        ts_ms=1,
        payload={"source": "manual", "reason": "test", "estop_triggered": True},
    )
    await rt._event(event)
    assert rt.ready and (await rt.store.events(trace))[-1]["event"] == "estop.ack"
    await rt._event(event.model_copy(update={"trace_id": trace_id()}))
    assert not rt.ready and rt.breaker.state == "CIRCUIT_OPEN"


def test_outlier_anchor_fit(slot):
    cal = DriftCalibrator(WeaverConfig())
    pairs = []
    for i in range(6):
        copy = slot.model_copy(deep=True)
        points = np.array(slot.calibration_points.physical_mm) + [90 * (i % 3), 185 * (i // 3)]
        copy.calibration_points.physical_mm = points.tolist()
        pairs.append((copy, points * 3 + (20 if i == 0 else 0)))
    assert cal._fit_anchors(pairs[:2], 0) is None
    h, error = cal._fit_anchors(pairs, 0)
    assert error < 0.001 and np.isclose(h[0, 0], 1 / 3)
