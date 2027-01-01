import json

import httpx
import pytest

from weaver.api.app import create_app
from weaver.config import WeaverConfig
from weaver.models import PowerControlMode, PowerReading, SlotSnapshot
from weaver.runtime.orchestrator import MultiSlotOrchestrator
from weaver.scheduler.arbiter import trace_id
from weaver.scheduler.fsm import SlotStateMachine

BASE = "/api/v1/racks/rack_01"


@pytest.fixture
async def power_env(tmp_path):
    cfg = WeaverConfig(
        artifacts=tmp_path,
        storage={"path": tmp_path / "power.db"},
        power_thermal={
            "start_pct": 30,
            "stop_pct": 80,
            "manual_charge_cutoff_pct": 95.0,
            "max_concurrent_charging": 2,
            "temp_high_c": 42.0,
            "temp_recover_c": 36.0,
        },
    )
    rt = MultiSlotOrchestrator(cfg)
    await rt.store.open()
    rt.connected = True
    rt.power_checked = True
    rt.arb.freeze(False)
    for sid in ("phone_01", "phone_02", "phone_03"):
        rt.slots[sid] = SlotStateMachine(SlotSnapshot(slot_id=sid, battery_pct=55, temp_c=30))
    calls: list[tuple[str, bool]] = []
    mode_resp: dict[str, int] = {"status": 200}

    def handler(req: httpx.Request) -> httpx.Response:
        trace = req.headers["x-loom-trace-id"]
        if req.method == "PATCH" and "/power/" in req.url.path:
            if mode_resp["status"] != 200:
                if mode_resp["status"] in (404, 405, 501):
                    return httpx.Response(mode_resp["status"])
                return httpx.Response(
                    mode_resp["status"],
                    json={
                        "error": {
                            "code": "HARDWARE_EXECUTION_ERROR",
                            "trace_id": trace,
                            "message": "power switch error",
                        }
                    },
                )
            sid = req.url.path.split("/")[-1]
            body = json.loads(req.content)
            calls.append((sid, body["charging"]))
            return httpx.Response(
                200,
                json={"trace_id": trace, "slot_id": sid, "charging": body["charging"]},
            )
        return httpx.Response(404)

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(handler)) as gw_http,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(cfg, rt)), base_url="http://test"
        ) as api,
    ):
        rt.gw.http = gw_http
        yield api, rt, calls, mode_resp
    await rt.close()


async def test_power_mode_api_lifecycle(power_env):
    api, rt, calls, _ = power_env

    # GET exposes power_mode and concurrency metadata.
    slots = (await api.get(BASE + "/slots")).json()
    assert len(slots) == 3
    assert slots[0]["power_mode"] == "auto"
    assert slots[0]["max_concurrent_charging"] == 2
    assert slots[0]["charging_count"] == 0
    single = (await api.get(BASE + "/slots/phone_01")).json()
    assert single["power_mode"] == "auto"
    rack = (await api.get(BASE)).json()
    assert rack["max_concurrent_charging"] == 2 and rack["charging_count"] == 0

    # force_on succeeds and is persisted.
    resp = await api.patch(BASE + "/slots/phone_01/power", json={"mode": "force_on"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["power_mode"] == "force_on" and data["charging"] is True
    assert data["charging_count"] == 1
    assert calls[-1] == ("phone_01", True)

    # Telemetry at 55% does not revoke or shut down force_on.
    await rt._update_power(
        {"phone_01": PowerReading(charging=True, battery_pct=55, temp_c=31)}, trace_id()
    )
    assert rt.slots["phone_01"].data.power_mode == PowerControlMode.FORCE_ON

    # Second slot force_on fills quota (2/2).
    resp = await api.patch(BASE + "/slots/phone_02/power", json={"mode": "force_on"})
    assert resp.status_code == 200 and resp.json()["charging_count"] == 2

    # Third slot force_on rejected with 409 Conflict when quota full.
    resp = await api.patch(BASE + "/slots/phone_03/power", json={"mode": "force_on"})
    assert resp.status_code == 409
    assert "并发充电上限" in resp.json()["detail"]

    # force_on on already-charging slot is idempotent and allowed.
    resp = await api.patch(BASE + "/slots/phone_01/power", json={"mode": "force_on"})
    assert resp.status_code == 200

    # force_off turns off immediately and resists low battery telemetry.
    resp = await api.patch(BASE + "/slots/phone_01/power", json={"mode": "force_off"})
    assert resp.status_code == 200 and resp.json()["charging"] is False
    assert calls[-1] == ("phone_01", False)
    await rt._update_power(
        {"phone_01": PowerReading(charging=False, battery_pct=20, temp_c=30)}, trace_id()
    )
    assert not rt.power.plan(auto_enabled=True)

    # Switching back to auto at 20% immediately triggers charging start.
    resp = await api.patch(BASE + "/slots/phone_01/power", json={"mode": "auto"})
    assert resp.status_code == 200 and resp.json()["charging"] is True
    assert calls[-1] == ("phone_01", True)


async def test_power_mode_thermal_conflict_and_auto_revocation(power_env):
    api, rt, calls, _ = power_env

    # Thermal high rejects force_on with 409.
    rt.slots["phone_01"].data.temp_c = 42.5
    resp = await api.patch(BASE + "/slots/phone_01/power", json={"mode": "force_on"})
    assert resp.status_code == 409
    assert "温度过高" in resp.json()["detail"]

    # force_on on phone_02, then thermal telemetry revokes it back to auto.
    resp = await api.patch(BASE + "/slots/phone_02/power", json={"mode": "force_on"})
    assert resp.status_code == 200
    await rt._update_power(
        {"phone_02": PowerReading(charging=True, battery_pct=60, temp_c=42.0)}, trace_id()
    )
    assert rt.slots["phone_02"].data.power_mode == PowerControlMode.AUTO
    assert rt.slots["phone_02"].data.hot is True
    await rt.power.reconcile(auto_enabled=lambda: False)
    assert calls[-1] == ("phone_02", False)

    # force_on on phone_03, then battery_full telemetry revokes it back to auto.
    resp = await api.patch(BASE + "/slots/phone_03/power", json={"mode": "force_on"})
    assert resp.status_code == 200
    await rt._update_power(
        {"phone_03": PowerReading(charging=True, battery_pct=95.0, temp_c=33.0)}, trace_id()
    )
    assert rt.slots["phone_03"].data.power_mode == PowerControlMode.AUTO
    await rt.power.reconcile(auto_enabled=lambda: False)
    assert calls[-1] == ("phone_03", False)


@pytest.mark.parametrize("status_code", [404, 405, 501])
async def test_power_mode_gateway_unsupported_degrades_gracefully(power_env, status_code):
    api, rt, _, mode_resp = power_env
    mode_resp["status"] = status_code

    resp = await api.patch(BASE + "/slots/phone_01/power", json={"mode": "force_on"})
    assert resp.status_code == 501
    assert "不支持可控电源" in resp.json()["detail"]
    assert rt.slots["phone_01"].data.power_mode == PowerControlMode.AUTO
    assert rt.gw.power_supported is False
    saved = await rt.store.slots(rt.rack)
    assert saved["phone_01"].power_mode == PowerControlMode.AUTO


async def test_power_mode_gateway_error_rolls_back_without_alarm(power_env):
    api, rt, _, mode_resp = power_env
    mode_resp["status"] = 500

    resp = await api.patch(BASE + "/slots/phone_01/power", json={"mode": "force_on"})
    assert resp.status_code == 502
    assert rt.slots["phone_01"].data.power_mode == PowerControlMode.AUTO
    assert not rt.gw.stopped.is_set()
