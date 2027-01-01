import asyncio
import sys

import httpx
import numpy as np
import pytest

from weaver.api.app import create_app
from weaver.artifacts import Artifacts
from weaver.cli import main
from weaver.clients.gateway import Alarm
from weaver.config import WeaverConfig
from weaver.models import SlotSnapshot
from weaver.runtime.orchestrator import MultiSlotOrchestrator
from weaver.scheduler.arbiter import Priority, Work, trace_id
from weaver.scheduler.fsm import SlotStateMachine

BASE = "/api/v1/racks/rack_01"
SINGLE = BASE + "/slots/phone_01"


@pytest.fixture
async def admin(tmp_path):
    cfg = WeaverConfig(
        artifacts=tmp_path,
        storage={"path": tmp_path / "s.db"},
        circuit_breaker={"max_reset_attempts": 0},
    )
    rt = MultiSlotOrchestrator(cfg)
    await rt.store.open()
    rt.connected = True
    rt.power_checked = True
    rt.arb.freeze(False)
    rt.slots["phone_01"] = SlotStateMachine(SlotSnapshot(slot_id="phone_01"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(cfg, rt)), base_url="http://test"
    ) as client:
        yield client, rt
    await rt.close()


@pytest.mark.parametrize(
    ("database", "fatal", "healthy"),
    [(True, False, True), (False, False, False), (True, True, False)],
)
async def test_health_while_connected(admin, database, fatal, healthy):
    c, rt = admin
    if not database:
        await rt.store.close()
    rt.fatal = fatal
    health = (await c.get("/health")).json()
    assert health["healthy"] is healthy
    assert health["database"] is database
    assert health["connected"] is True
    assert health["fatal"] is fatal
    assert health["breaker"] == "CLOSED"
    assert health["version"]


async def test_controls(admin, monkeypatch):
    c, rt = admin
    rt.cfg.scheduler.policies.update(phone_01="feed_scroll", phone_99="target_grid")
    rack = (await c.get(BASE)).json()
    assert (await c.get("/api/v1/racks")).json() == [rack]
    assert rack["slot_policies"] == {"phone_01": "feed_scroll"}
    assert rack["charging_limit"] == 2
    assert (await c.get(BASE + "/slots")).json() == [(await c.get(SINGLE)).json()]
    for url in [
        BASE + "2",
        SINGLE + "2",
        "/api/v1/traces/x",
        "/api/v1/slots/phone_01/latest-overlay.png",
    ]:
        assert (await c.get(url)).status_code == 404
    for url in [BASE, SINGLE]:
        assert (await c.post(url + "/pause")).json()["paused"]
        assert (await c.post(SINGLE + "/tasks", json={})).status_code == 409
        assert not (await c.post(url + "/resume")).json()["paused"]
    assert (await c.post(SINGLE + "/tasks", json={"kind": "inject"})).status_code == 422
    trace = (await c.post(SINGLE + "/tasks", json={"kind": "recalibrate"})).json()["trace_id"]
    assert rt.arb.queue[0][2].trace == trace
    first = (await c.get("/api/v1/traces")).json()[0]
    assert first["trace_id"] == trace and first["latest_event"] == "queued"
    assert (await c.get("/api/v1/traces/" + trace)).json()["events"][0]["event"] == "queued"
    url = BASE + "/reset-breaker"
    assert (await c.post(url)).status_code == 409
    rt.alarm(Alarm("RACK_ALARMED", "a", "test"))
    health = (await c.get("/health")).json()
    assert health["healthy"] is True and health["breaker"] == "RECOVERING"
    await rt.breaker.recover()

    async def status(trace):
        return {"state": "idle", "z_is_down": False}

    monkeypatch.setattr(rt.gw, "status", status)
    assert (await c.post(url)).json()["breaker"] == "CLOSED"


async def test_overlay_allowlist(admin):
    c, rt = admin
    trace = trace_id()
    out = Artifacts(rt.cfg.artifacts, trace)
    out.overlay("preview", np.zeros((10, 10, 3), np.uint8))
    filename = "01-preview.png"
    url = f"/api/v1/traces/{trace}/artifacts/"
    assert (await c.get(url + filename)).status_code == 404
    await rt.store.log(rt.rack, "phone_01", trace, "snapshot", file=filename)
    for path in [url + filename, "/api/v1/slots/phone_01/latest-overlay.png"]:
        r = await c.get(path)
        assert r.headers["content-type"] == "image/png" and r.content.startswith(b"\x89PNG")
    for name in [
        "events.jsonl",
        "%2e%2e%5cs.db",
        "..%2Fsecret.png",
        "03-after.png",
        filename + "%3Adata",
    ]:
        assert (await c.get(url + name)).status_code == 404


async def test_offline_start(tmp_path):
    cfg = WeaverConfig(gateway_url="http://127.0.0.1:1", storage={"path": tmp_path / "offline.db"})
    app = create_app(cfg)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert not (await client.get("/health")).json()["healthy"]


async def test_supervisor_fails_closed(admin):
    c, rt = admin

    async def abort():
        raise RuntimeError("unexpected worker exit")

    t = asyncio.create_task(abort())
    await asyncio.gather(t, return_exceptions=True)
    rt._supervise(t)
    assert rt.arb.frozen and rt.gw.stopped.is_set()
    assert (await c.get("/health")).json()["fatal"]


async def test_sentry_and_failed_calibration(admin, monkeypatch):
    c, rt = admin
    rt.set_auto_cruise(True)
    key = "phone_01"
    rt.current = Work("phone_02")
    rt._changes({key: 9.0})
    rt._changes({key: 9.0})
    assert len(rt.arb.queue) == 1
    async with rt.arb.window() as work:
        assert work.priority == Priority.HIGH and work.source == "sentry"
    f = rt.slots[key]
    f.mark_drift(0)
    rt.current = Work(key, Priority.HIGH, "recover")

    async def reject(trace, recalibrate):
        raise ValueError("unsafe geometry")

    monkeypatch.setattr(rt._runner(rt.current), "run_managed", reject)
    for _ in range(f.limit):
        await rt._execute(Work(key, Priority.HIGH, "recover"), True, 0)
    assert f.data.faulted and f.data.calibration_failures == f.limit
    with pytest.raises(RuntimeError):
        rt._permit()
    assert (await c.post(SINGLE + "/tasks", json={})).status_code == 409
    assert (await c.post(SINGLE + "/tasks", json={"kind": "recalibrate"})).status_code == 202


async def test_rest_alarm_freezes_runtime(admin):
    _, rt = admin

    def reject(req):
        return httpx.Response(
            409,
            json={
                "error": {
                    "code": "RACK_ALARMED",
                    "message": "alarm",
                    "trace_id": req.headers["X-Loom-Trace-Id"],
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(reject)) as http:
        rt.gw.http = http
        rt.current = Work("phone_01", Priority.HIGH)
        await rt._execute(rt.current, False, 0)
        assert rt.arb.frozen and rt.reset_needed.is_set()
        assert rt.breaker.state == "RECOVERING"


async def test_poll_fallback(admin, monkeypatch):
    _, rt = admin
    rt.cfg.power_thermal.poll_s = 0.025

    async def unsupported(trace):
        rt.gw.power_supported = False
        return None

    monkeypatch.setattr(rt.gw, "power", unsupported)
    rt.tasks.append(asyncio.create_task(rt._energy()))
    async with asyncio.timeout(2):
        while len(await rt.store.traces()) == 0 or rt.gw.power_supported is None:
            await asyncio.sleep(0.01)
    assert rt.ready and rt.last_power_ms is None


@pytest.mark.parametrize(
    "args",
    [
        ["status"],
        ["pause", "--slot", "phone_02"],
        ["resume"],
        ["reset-breaker", "--reset"],
        ["serve", "--db", "tmp.db"],
    ],
)
def test_cli_ops(args, monkeypatch):
    calls = []

    def send(self, request, **kwargs):
        calls.append(request)
        return httpx.Response(200, json={}, request=request)

    monkeypatch.setattr(httpx.Client, "send", send)
    monkeypatch.setattr("weaver.cli.uvicorn.run", lambda *a, **k: calls.append(k))
    monkeypatch.setattr(sys, "argv", ["weaver", *args])
    main()
    assert len(calls) == 1
    if args[0] == "serve":
        assert calls[0]["timeout_graceful_shutdown"] == 2


async def test_event_hub_close_wakes_listeners():
    import asyncio

    from weaver.runtime.events import EventHub

    hub = EventHub("rack_01")
    q: asyncio.Queue[str] = asyncio.Queue(4)
    q.put_nowait("stale")
    hub.listeners[q] = None
    hub.close()
    assert not hub.listeners
    assert q.get_nowait() == ""
    assert q.empty()


async def test_console_scope_and_queue(admin):
    client, rt = admin
    page = await client.get("/")
    assert page.headers["content-type"].startswith("text/html")
    assert "default-src 'self'" in page.headers["content-security-policy"]
    for marker in [
        "暂停机柜",
        "暂停槽位",
        "注入任务",
        "解除熔断",
        "刷新叠图",
        "任务队列",
        "运行轨迹",
        "默认策略",
        "确认复位并解除",
        "Ant Design",
        "--ant-color-primary",
        "/api/v1/traces",
        "latest-overlay.png",
        "fetch(",
    ]:
        assert marker in page.text
    assert "https://" not in page.text and "<script src" not in page.text
    assert (
        await client.post(BASE + "/pause", headers={"Origin": "http://other"})
    ).status_code == 403
    assert not rt.breaker.paused
    t = trace_id()
    await rt.store.log("other", "phone_01", t, "snapshot", file="01-before.png")
    assert (await client.get("/api/v1/traces/" + t)).status_code == 404
    assert not (await client.get("/api/v1/traces")).json()
    result = await client.post(SINGLE + "/tasks", json={"policy": "feed_scroll"})
    assert result.status_code == 202
    rack = (await client.get(BASE)).json()
    assert rack["queue"][0]["trace_id"] == result.json()["trace_id"]
    assert rack["queue_length"] == 1 and rack["ready"]
    assert not (await client.get("/api/v1/traces?slot_id=absent")).json()
    assert (await client.get("/api/v1/traces?limit=0")).status_code == 422


async def test_second_drift_is_isolated(admin, monkeypatch):
    from weaver.loop.runner import DriftDetected

    _, rt = admin
    task = Work("phone_01", Priority.HIGH, source="retry")

    async def fail(trace, cal):
        raise DriftDetected()

    monkeypatch.setattr(rt._runner(task), "run_managed", fail)
    await rt._execute(task, False, 0)
    assert rt.slots["phone_01"].data.faulted and not rt.pending


@pytest.mark.parametrize(("args", "port"), [([], 18001), (["--port", "18002"], 18002)])
def test_serve_port_override(monkeypatch, args, port):
    seen = []
    monkeypatch.setenv("WEAVER_API_PORT", "18001")
    monkeypatch.setattr("weaver.cli.uvicorn.run", lambda *a, **k: seen.append(k["port"]))
    monkeypatch.setattr(sys, "argv", ["weaver", "serve", "--preset", "virtual", *args])
    main()
    assert seen == [port]


async def test_console_opens_only_after_binding(tmp_path, monkeypatch):
    import uvicorn

    from weaver.cli import ConsoleServer

    cfg = WeaverConfig(gateway_url="http://127.0.0.1:1", storage={"path": tmp_path / "web.db"})
    server = ConsoleServer(
        uvicorn.Config(create_app(cfg), host="127.0.0.1", port=0, log_level="error")
    )
    opened = []

    def browser(url):
        assert server.started
        opened.append(httpx.get(url, trust_env=False, timeout=5).status_code)
        return True

    monkeypatch.setattr("weaver.cli.webbrowser.open", browser)
    service = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not opened and not service.done():
                await asyncio.sleep(0.02)
        assert opened == [200]
    finally:
        server.should_exit = True
        await service


async def test_connect_roster_change_and_shared_calibrator(admin, monkeypatch):
    from weaver.models import CalibrationPoints, Slot
    from weaver.vision.geometry import rectangle

    _, rt = admin

    def make_slot(slot_id: str) -> Slot:
        return Slot(
            slot_id=slot_id,
            screen_resolution=(720, 1600),
            safe_margin_mm=2.0,
            calibration_points=CalibrationPoints(
                pixel=rectangle((720, 1600)), physical_mm=((0, 0), (70, 0), (70, 155), (0, 155))
            ),
        )

    async def status(trace):
        return {"state": "idle", "z_is_down": False}

    roster = {"phone_01": make_slot("phone_01"), "phone_02": make_slot("phone_02")}

    async def slots(trace):
        return roster

    monkeypatch.setattr(rt.gw, "status", status)
    monkeypatch.setattr(rt.gw, "slots", slots)
    await rt._connect()
    assert set(rt.slots) == {"phone_01", "phone_02"}
    r1 = rt._runner(Work("phone_01"))
    r2 = rt._runner(Work("phone_02"))
    assert r1.cal is rt.calibrator and r2.cal is rt.calibrator

    # 移除 phone_01 并新增 phone_03，不应抛异常也不应残留旧槽 runner / 排队任务。
    rt.arb.submit(Work("phone_01"))
    roster = {"phone_02": make_slot("phone_02"), "phone_03": make_slot("phone_03")}
    await rt._connect()
    assert set(rt.slots) == {"phone_02", "phone_03"}
    assert set(rt.geometry) == {"phone_02", "phone_03"}
    assert all(k[0] != "phone_01" for k in rt.runners)
    assert all(w.slot_id != "phone_01" for _, _, w in rt.arb.queue)
    assert not rt._allowed(Work("phone_01"))


async def test_energy_error_keeps_power_unchecked(admin, monkeypatch):
    _, rt = admin
    rt.power_checked = False
    rt.cfg.power_thermal.poll_s = 0.02

    async def boom(trace):
        raise RuntimeError("transient error")

    monkeypatch.setattr(rt.gw, "power", boom)
    task = asyncio.create_task(rt._energy())
    try:
        async with asyncio.timeout(2):
            while not any(t["latest_event"] == "power.error" for t in await rt.store.traces()):
                await asyncio.sleep(0.01)
        assert not rt.power_checked
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_same_origin_blocks_mutating_methods(admin, method):
    client, _ = admin
    resp = await client.request(method, BASE + "/pause", headers={"Origin": "http://evil.test"})
    assert resp.status_code == 403
