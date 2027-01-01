import json

import httpx
import pytest
from websockets.asyncio.server import serve

from weaver.clients.gateway import Alarm, GatewayClient
from weaver.config import BreakerConfig, PowerConfig, WeaverConfig
from weaver.models import PowerControlMode, PowerReading, SlotSnapshot
from weaver.ops.circuit_breaker import AlarmCircuitBreaker, CircuitState
from weaver.ops.power_thermal import PowerThermalGuard
from weaver.scheduler.arbiter import RackArbiter
from weaver.scheduler.fsm import SlotStateMachine
from weaver.storage.store import StateStore


@pytest.fixture
async def store(tmp_path):
    db = StateStore(tmp_path / "ops.db")
    await db.open()
    yield db
    await db.close()


@pytest.mark.parametrize("code", [404, 405, 501])
async def test_power_unavailable(code, caplog):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(code))
    ) as http:
        gw = GatewayClient(WeaverConfig(), http)
        assert await gw.power("probe") is None
        assert await gw.charge("a", "s", False) is None
        assert not gw.power_supported and "unavailable" in caplog.text


async def test_thermal_and_quota(store):
    slots = {k: SlotStateMachine(SlotSnapshot(slot_id=k)) for k in "abc"}
    changes = []

    def respond(r):
        d = {"trace_id": r.headers["x-loom-trace-id"]}
        if r.method == "GET":
            return httpx.Response(
                200,
                json=d
                | {
                    "slots": {
                        k: {"battery_pct": v} for k, v in zip("abc", [30, 15, 10], strict=True)
                    }
                },
            )
        key = r.url.path.split("/")[-1]
        data = json.loads(r.content)
        changes.append((key, data["charging"]))
        return httpx.Response(200, json=d | data | {"slot_id": key})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        gw = GatewayClient(WeaverConfig(), http)
        guard = PowerThermalGuard(PowerConfig(), slots, gw, store)
        guard.ingest(await gw.power("boot"))
        await guard.reconcile()
        assert changes == [("c", True), ("b", True)]
        guard.ingest({"c": PowerReading(charging=True, battery_pct=29, temp_c=41)})
        assert not guard.plan()
        guard.ingest({"c": PowerReading(charging=True, temp_c=42)})
        await guard.reconcile(can_start=lambda: False)
        assert changes == [("c", True), ("b", True), ("c", False)]
        guard.ingest({"c": PowerReading(charging=False, temp_c=36)})
        await guard.reconcile(can_start=lambda: True)
        assert changes[-1] == ("c", True)
        guard.ingest({"c": PowerReading(charging=True, battery_pct=80)})
        await guard.reconcile()
        assert changes[-2:] == [("c", False), ("a", True)]
        guard.ingest({"a": PowerReading(charging=True, battery_pct=79)})
        assert not guard.plan()
        guard.ingest({"a": PowerReading(charging=True, temp_c=42, battery_pct=50)})
        await guard.reconcile()
        assert slots["a"].blocked and changes[-1] == ("a", False)
        guard.ingest({"a": PowerReading(temp_c=37)})
        assert slots["a"].blocked
        guard.ingest({"a": PowerReading(temp_c=36)})
        assert not slots["a"].blocked and guard.plan() == [("a", True)]


async def test_latch_recovery_and_restart(store):
    calls = []
    unsafe = True

    def respond(r):
        trace = r.headers["x-loom-trace-id"]
        if r.method == "POST":
            assert json.loads(r.content) == {"home": False}
            calls.append(trace)
        return httpx.Response(200, json={"trace_id": trace, "state": "idle", "z_is_down": unsafe})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        gw = GatewayClient(WeaverConfig(), http)
        arb = RackArbiter(gw.rack)
        cfg = BreakerConfig(backoff_ms=1)
        cb = AlarmCircuitBreaker(cfg, gw, arb, store)
        alarm = Alarm("hardware.alarm", "t", "fault")
        cb.freeze(alarm)
        assert arb.frozen and gw.stopped.is_set()
        assert not await cb.recover()
        assert not await cb.recover() and len(calls) == 2
        cb = AlarmCircuitBreaker(cfg, gw, arb, store)
        await cb.restore()
        assert cb.state == CircuitState.CIRCUIT_OPEN
        unsafe = False
        assert await cb.recover(manual=True, reset=False)
        cb.freeze(alarm)
        assert await cb.recover() and len(calls) == 3
        assert not arb.frozen and not gw.stopped.is_set()


async def test_stream_reconnect():
    calls = []

    async def handle(ws):
        calls.append(1)
        if len(calls) > 1:
            await ws.send(
                json.dumps(
                    dict(
                        event_id="e",
                        trace_id="t",
                        rack_id="rack_01",
                        ts_ms=1,
                        type="hardware.alarm",
                        payload={},
                    )
                )
            )

    async with serve(handle, "127.0.0.1", 0) as server, httpx.AsyncClient() as http:
        gw = GatewayClient(
            WeaverConfig(gateway_url=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"), http
        )
        stream = gw.stream(1)
        assert [await anext(stream) for _ in range(3)] == ["connected", "disconnected", "connected"]
        assert (await anext(stream)).type == "hardware.alarm" and gw.stopped.is_set()
        await stream.aclose()


async def test_partial_telemetry_does_not_preempt_charging(store):
    slots = {k: SlotStateMachine(SlotSnapshot(slot_id=k)) for k in "ab"}
    async with httpx.AsyncClient(trust_env=False) as http:
        guard = PowerThermalGuard(
            PowerConfig(max_concurrent_charging=1),
            slots,
            GatewayClient(WeaverConfig(), http),
            store,
        )
        guard.ingest({"a": PowerReading(charging=True, battery_pct=79, fan_rpm=900)})
        guard.ingest({"a": PowerReading(temp_c=40), "b": PowerReading(battery_pct=15)})
        assert not guard.plan() and slots["a"].data.fan_rpm == 900
        guard.ingest({"a": PowerReading(battery_pct=80)})
        assert guard.plan() == [("a", False), ("b", True)]


async def test_reset_ceiling_and_repeated_manual_release(store):
    with pytest.raises(ValueError):
        BreakerConfig(max_reset_attempts=3)
    requests = []

    def respond(req):
        requests.append(req.method)
        return httpx.Response(
            200,
            json={"trace_id": req.headers["x-loom-trace-id"], "state": "idle", "z_is_down": False},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        gw = GatewayClient(WeaverConfig(), http)
        cb = AlarmCircuitBreaker(
            BreakerConfig(max_reset_attempts=0), gw, RackArbiter(gw.rack), store
        )
        cb.freeze(Alarm("hardware.alarm", "fault", "stop"))
        assert not await cb.recover()
        assert await cb.recover(manual=True)
        assert not await cb.recover(manual=True)
        assert requests == ["POST", "GET"]


async def test_manual_force_on_and_off_with_safety_redlines(store):
    slots = {k: SlotStateMachine(SlotSnapshot(slot_id=k)) for k in "abc"}
    changes: list[tuple[str, bool]] = []

    def respond(r):
        d = {"trace_id": r.headers["x-loom-trace-id"]}
        key = r.url.path.split("/")[-1]
        data = json.loads(r.content)
        changes.append((key, data["charging"]))
        return httpx.Response(200, json=d | data | {"slot_id": key})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        gw = GatewayClient(WeaverConfig(), http)
        guard = PowerThermalGuard(
            PowerConfig(max_concurrent_charging=2, manual_charge_cutoff_pct=95.0),
            slots,
            gw,
            store,
        )

        # force_on at normal battery (55%) and above stop_pct (85% < 95%) is NOT turned off.
        slots["a"].data.power_mode = PowerControlMode.FORCE_ON
        guard.ingest({"a": PowerReading(charging=False, battery_pct=55, temp_c=30)})
        await guard.reconcile(auto_enabled=lambda: False)
        assert changes[-1] == ("a", True)
        guard.ingest({"a": PowerReading(charging=True, battery_pct=85, temp_c=32)})
        assert not guard.plan(auto_enabled=True)
        assert not guard.plan(auto_enabled=False)

        # force_off at low battery (20%) is NOT started and cuts off if charging=True.
        slots["b"].data.power_mode = PowerControlMode.FORCE_OFF
        guard.ingest({"b": PowerReading(charging=True, battery_pct=20, temp_c=30)})
        await guard.reconcile(auto_enabled=lambda: True)
        assert changes[-1] == ("b", False)
        guard.ingest({"b": PowerReading(charging=False, battery_pct=15, temp_c=30)})
        assert not guard.plan(auto_enabled=True)

        # Redline 3: force_on counts toward max_concurrent_charging quota.
        slots["c"].data.power_mode = PowerControlMode.FORCE_ON
        guard.ingest({"c": PowerReading(charging=False, battery_pct=50, temp_c=30)})
        await guard.reconcile(auto_enabled=lambda: True)
        assert changes[-1] == ("c", True)
        slots["b"].data.power_mode = PowerControlMode.AUTO
        guard.ingest({"b": PowerReading(charging=False, battery_pct=15, temp_c=30)})
        assert not guard.plan(auto_enabled=True)

        # Redline 1: thermal_high wins even when battery_pct >= manual_charge_cutoff_pct.
        revoked = guard.ingest({"a": PowerReading(charging=True, battery_pct=96, temp_c=42)})
        assert len(revoked) == 1 and revoked[0].reason == "thermal_high"
        assert slots["a"].data.power_mode == PowerControlMode.AUTO and slots["a"].data.hot
        await guard.reconcile(auto_enabled=lambda: False)
        assert changes[-1] == ("a", False)
        events = [
            e
            for t in await store.traces(20)
            for e in await store.events(t["trace_id"])
            if e["event"] == "power.override_revoked"
        ]
        assert any(e["payload"]["reason"] == "thermal_high" for e in events)

        # Redline 2: battery_full auto-releases force_on and cuts charging.
        revoked = guard.ingest({"c": PowerReading(charging=True, battery_pct=95, temp_c=34)})
        assert len(revoked) == 1 and revoked[0].reason == "battery_full"
        assert slots["c"].data.power_mode == PowerControlMode.AUTO
        await guard.reconcile(auto_enabled=lambda: False)
        assert changes[-1] == ("c", False)
        events = [
            e
            for t in await store.traces(20)
            for e in await store.events(t["trace_id"])
            if e["event"] == "power.override_revoked"
        ]
        assert any(e["payload"]["reason"] == "battery_full" for e in events)


async def test_standby_skips_auto_low_battery_writes(store):
    slots = {"a": SlotStateMachine(SlotSnapshot(slot_id="a"))}
    async with httpx.AsyncClient(trust_env=False) as http:
        guard = PowerThermalGuard(PowerConfig(), slots, GatewayClient(WeaverConfig(), http), store)
        guard.ingest({"a": PowerReading(charging=False, battery_pct=10, temp_c=30)})
        assert guard.plan(auto_enabled=True) == [("a", True)]
        assert guard.plan(auto_enabled=False) == []
