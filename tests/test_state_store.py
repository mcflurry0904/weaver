import asyncio

import pytest

from weaver.config import PowerConfig, WeaverConfig, load_config
from weaver.models import PowerControlMode, SlotSnapshot
from weaver.storage.store import StateStore


async def test_store(tmp_path):
    store = StateStore(tmp_path / "work" / "rack.db")
    await store.open()
    try:
        assert await store.healthy()
        assert await store.rack("a") == (False, "CLOSED")
        assert await store.latest_overlay("s") is None
        await store.save_rack("a", True, "CIRCUIT_OPEN")
        await store.save_slot("a", SlotSnapshot(slot_id="s", charging=True))
        await store.save_slot("a", SlotSnapshot(slot_id="s", temp_c=43))
        await asyncio.gather(
            *(store.log("a", "s", "t", "power.telemetry", temp_c=i) for i in range(10))
        )
        await store.log("a", "s", "u", "snapshot", file="test.png", ts_ms=100)
        assert (await store.traces(1))[0]["trace_id"] == "u"
        assert len(await store.events("t")) == 10
        assert not await store.events("' OR 1=1")
    finally:
        await store.close()
    assert not await store.healthy()
    await store.open()
    try:
        assert await store.latest_overlay("s") == ("u", "test.png")
        assert (await store.slots("a"))["s"].temp_c == 43
        assert not await store.slots("b")
        assert await store.rack("a") == (True, "CIRCUIT_OPEN")
    finally:
        await store.close()


@pytest.mark.parametrize(
    "data",
    [
        {"scheduler": {"min_active": 4}},
        {"power_thermal": {"temp_high_c": 35}},
        {"api": {"port": 0}},
        {"circuit_breaker": {"max_reset_attempts": -1}},
    ],
)
def test_config(data):
    with pytest.raises(ValueError):
        WeaverConfig.model_validate(data)
    assert load_config(preset="virtual").scheduler.policies["phone_02"] == "feed_scroll"
    assert load_config().api.port == 8790


def test_workspace_overrides(monkeypatch):
    monkeypatch.setenv("WEAVER_API_PORT", "18790")
    monkeypatch.setenv("LOOM_GATEWAY_URL", "http://127.0.0.1:18760/")
    cfg = load_config(preset="virtual")
    assert cfg.api.port == 18790 and cfg.gateway_url == "http://127.0.0.1:18760"
    monkeypatch.setenv("WEAVER_API_PORT", "65536")
    with pytest.raises(ValueError):
        load_config()


async def test_rack_scoped_audit(tmp_path):
    store = StateStore(tmp_path / "audit.db")
    await store.open()
    try:
        for rack in ("a", "b"):
            await store.log(rack, "same", "shared", "snapshot", file=rack + ".png")
            await store.log(rack, "other", "alert", "hardware.alarm", reason="test")
        assert await store.latest_overlay("same", rack="a") == ("shared", "a.png")
        assert (await store.events("shared", rack="a"))[0]["rack_id"] == "a"
        assert len(await store.events("alert", rack="b")) == 1
        rows = await store.traces(rack="b", slot="same")
        assert len(rows) == 1 and rows[0]["trace_id"] == "shared"
        await store.log("a", "same", "shared", "failed", ts_ms=1)
        assert (await store.traces(1, rack="a"))[0]["latest_event"] == "failed"
        assert (await store.traces(rack="b", slot="same"))[0]["latest_event"] == "snapshot"
        assert not await store.traces(rack="a' OR 1=1")
    finally:
        await store.close()


async def test_store_close_before_open(tmp_path):
    store = StateStore(tmp_path / "never_opened.db")
    assert not await store.healthy()
    await store.close()


async def test_power_mode_persistence_and_legacy_migration(tmp_path):
    import json
    import sqlite3

    db_path = tmp_path / "legacy_power.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE slots(rack TEXT, slot TEXT, data TEXT NOT NULL, PRIMARY KEY(rack,slot))")
    conn.execute(
        "INSERT INTO slots VALUES(?,?,?)",
        ("r1", "s1", json.dumps({"slot_id": "s1", "battery_pct": 50})),
    )
    conn.execute(
        "INSERT INTO slots VALUES(?,?,?)",
        ("r1", "s2", json.dumps({"slot_id": "s2", "power_mode": "invalid_mode"})),
    )
    conn.commit()
    conn.close()

    store = StateStore(db_path)
    await store.open()
    try:
        loaded = await store.slots("r1")
        assert loaded["s1"].power_mode == PowerControlMode.AUTO
        assert loaded["s2"].power_mode == PowerControlMode.AUTO
        loaded["s1"].power_mode = PowerControlMode.FORCE_ON
        loaded["s2"].power_mode = PowerControlMode.FORCE_OFF
        await store.save_slot("r1", loaded["s1"])
        await store.save_slot("r1", loaded["s2"])
    finally:
        await store.close()

    await store.open()
    try:
        reloaded = await store.slots("r1")
        assert reloaded["s1"].power_mode == PowerControlMode.FORCE_ON
        assert reloaded["s2"].power_mode == PowerControlMode.FORCE_OFF
    finally:
        await store.close()


def test_manual_charge_cutoff_config():
    assert PowerConfig().manual_charge_cutoff_pct == 95.0
    assert PowerConfig(manual_charge_cutoff_pct=90.0).manual_charge_cutoff_pct == 90.0
    with pytest.raises(ValueError):
        PowerConfig(manual_charge_cutoff_pct=0)
    with pytest.raises(ValueError):
        PowerConfig(manual_charge_cutoff_pct=101)


async def test_brain_audit_tables(tmp_path):
    store = StateStore(tmp_path / "brain.db")
    await store.open()
    try:
        await store.save_mission(
            "rack_01", "m_1", "ACTIVE", {"title": "8槽巡检", "created_ms": 1000}
        )
        missions = await store.missions("rack_01")
        assert len(missions) == 1 and missions[0]["mission_id"] == "m_1"
        await store.log_brain_decision(
            "rack_01", "switch_cloth", "playground -> demo_social", "连续失败 3 次", slot_id="phone_03"
        )
        decisions = await store.brain_decisions("rack_01")
        assert len(decisions) == 1 and decisions[0]["shadow"] is True
        await store.record_llm_usage("rack_01", "router", "fast", "mock", "m", 10, 5, 15, 22.0, True)
        summary = await store.llm_usage_summary("rack_01")
        assert summary == {"calls": 1, "ok_calls": 1, "total_tokens": 15}
    finally:
        await store.close()
