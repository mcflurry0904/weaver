"""默认待命只读，显式任务和巡航通过同一个机柜执行窗口。"""

import asyncio
import json
import sys
from contextlib import aclosing

import pytest
from test_phase2_multi_slot_e2e_mock import BASE, KEYS, serve, wait
from test_phase2_multi_slot_e2e_mock import matrix as matrix

from weaver import cli
from weaver.macros.engine import MacroEngine
from weaver.macros.models import MacroGoal
from weaver.models import SlotSnapshot
from weaver.storage.store import StateStore

AUTO = BASE + "/auto-cruise"
PHONE = BASE + "/slots/" + KEYS[0]
MACROS = "/api/v1/macros"


async def assert_idle(rt, api, gw):
    writes = gw.writes.copy()
    # 等待多个调度周期，不能只检查队列刚清空的瞬间。
    await asyncio.sleep(0.18)
    assert gw.writes == writes and not gw.collisions
    assert rt.ready and rt.standby and not rt.auto_cruise_enabled
    assert not rt.scheduler.active and not rt.arb.queue and not rt.arb.lock.locked()
    assert not rt.arb.gate.waiters and not rt.queue()
    for path in (BASE, "/health"):
        status = (await api.get(path)).raise_for_status().json()
        assert status["standby"] and not status["auto_cruise_enabled"]


async def test_standby_observes_without_gateway_writes_even_after_reconnect(matrix):
    # 模拟机柜已被别的控制端占用，且有低电量机位。
    matrix.occupied = True
    matrix.power[KEYS[0]]["battery_pct"] = 8
    async with serve(matrix.cfg) as (rt, api):
        await wait(lambda: rt.ready and rt.sentry.state()["frame_id"] is not None)
        assert rt.slots[KEYS[0]].data.battery_pct == 8
        matrix.power[KEYS[1]]["temp_c"] = 37
        await matrix.emit()
        await wait(lambda: rt.slots[KEYS[1]].data.temp_c == 37)
        await assert_idle(rt, api, matrix)
        old = matrix.ws
        await old.close()
        await wait(lambda: matrix.ws is not old and rt.ready)
        await assert_idle(rt, api, matrix)
        assert matrix.writes == matrix.calls == [] and rt.scheduler.turn == 0


async def test_standby_runs_only_the_requested_macro_and_manual_swipe(matrix):
    async with serve(matrix.cfg) as (rt, api):
        await wait(lambda: rt.ready)
        parsed = await api.post(MACROS + "/parse", json={"text": "连击 1 次靶心"})
        goal = parsed.raise_for_status().json()
        issued = await api.post(PHONE + "/macros", json=goal)
        run_id = issued.raise_for_status().json()["run_id"]
        run = rt.macros.get(run_id)
        await wait(lambda: run.status == "AWAITING_APPROVAL" and rt.current is None)
        assert not any(matrix.counts.values()) and not rt.arb.lock.locked()
        assert not rt.auto_cruise_enabled
        path = MACROS + "/" + run_id
        (await api.post(path + "/approve")).raise_for_status()
        await wait(lambda: not run.active and rt.current is None)
        assert (await api.get(path)).json()["status"] == "COMPLETED"
        assert matrix.counts[KEYS[0]] == sum(matrix.counts.values()) == 1
        await assert_idle(rt, api, matrix)

        swipe = await api.post(
            BASE + "/slots/" + KEYS[1] + "/tasks", json={"policy": "feed_scroll"}
        )
        assert swipe.status_code == 202
        await wait(lambda: rt.slots[KEYS[1]].data.completed == 1 and rt.current is None)
        await assert_idle(rt, api, matrix)
        assert [a["type"] for a in matrix.calls if "phone_id" in a] == ["tap", "swipe"]
        assert matrix.counts[KEYS[1]] == 1


async def test_cruise_stop_drains_only_current_action_and_broadcasts(matrix, monkeypatch):
    async with serve(matrix.cfg) as (rt, api):
        await wait(lambda: rt.ready)
        moved, proceed = asyncio.Event(), asyncio.Event()
        action = rt.gw.action

        async def hold_first_move(*args, **kwargs):
            ack = await action(*args, **kwargs)
            moved.set()
            await proceed.wait()
            return ack

        monkeypatch.setattr(rt.gw, "action", hold_first_move)
        async with aclosing(rt.hub.stream(None, rt.snapshot)) as stream:
            snapshot = json.loads((await anext(stream)).split("data: ")[1])["payload"]
            assert snapshot["rack"]["standby"]
            assert (await api.post(AUTO, json={"enabled": "false"})).status_code == 422
            start = await api.post(AUTO, json={"enabled": True})
            assert start.raise_for_status().json()["auto_cruise_enabled"]
            await wait(moved.is_set)
            active = rt.current.slot_id
            # 模拟哨兵在当前窗口内排入另一槽的高优先级变化任务。
            other = next(key for key in KEYS if key != active)
            rt._changes({other: 20.0})
            assert any(w.slot_id == other for _, _, w in rt.arb.queue)
            stop = (await api.post(AUTO, json={"enabled": False})).raise_for_status().json()
            assert not stop["auto_cruise_enabled"] and not stop["standby"]
            proceed.set()
            await wait(lambda: rt.standby)
            assert matrix.counts[active] == sum(matrix.counts.values()) == 1
            await assert_idle(rt, api, matrix)
            seen = []
            async with asyncio.timeout(5):
                async for frame in stream:
                    if frame.startswith("event: rack.updated"):
                        status = json.loads(frame.split("data: ")[1])["payload"]
                        seen.append((status["auto_cruise_enabled"], status["standby"]))
                        if seen[-1] == (False, True):
                            break
            assert (True, False) in seen and seen[-1] == (False, True)


async def test_pause_and_estop_cannot_be_bypassed_by_cruise_or_manual_requests(matrix):
    async with serve(matrix.cfg) as (rt, api):
        await wait(lambda: rt.ready)
        for endpoint in ("pause", "estop"):
            body = {"confirmed": True, "reason": "离线验证"} if endpoint == "estop" else None
            result = (await api.post(BASE + "/" + endpoint, json=body)).raise_for_status().json()
            assert not result["ready"] and not result["standby"]
            assert (await api.post(AUTO, json={"enabled": True})).status_code == 409
            assert (await api.post(PHONE + "/tasks", json={})).status_code == 409
            macro = await api.post(PHONE + "/macros", json={"skill": "target_burst"})
            assert macro.status_code == 409
            assert (await api.post(BASE + "/sentry/sweep")).status_code == 409
            if endpoint == "pause":
                assert (await api.post(BASE + "/resume")).json()["standby"]
            else:
                assert (await api.get("/health")).json()["breaker"] == "OPEN"
                release = await api.post(BASE + "/reset-breaker", json={"reset": True})
                assert release.raise_for_status().json()["standby"]
            await assert_idle(rt, api, matrix)
        assert matrix.writes == ["estop", "reset"]


@pytest.mark.parametrize("env,flags", [("1", []), ("0", ["--autostart"])])
async def test_serve_autostart_drives_the_mock_gateway(matrix, tmp_path, monkeypatch, env, flags):
    path = tmp_path / "weaver.json"
    path.write_text(matrix.cfg.model_dump_json(), encoding="utf8")
    monkeypatch.delenv("LOOM_GATEWAY_URL", raising=False)
    monkeypatch.setenv("WEAVER_AUTOSTART", env)
    monkeypatch.setattr(sys, "argv", ["weaver", "serve", "--config", str(path), *flags])
    configs = []
    monkeypatch.setattr(cli, "create_app", configs.append)
    monkeypatch.setattr(cli.uvicorn, "run", lambda *a, **kw: None)
    cli.main()
    async with serve(configs[0]) as (rt, api):
        await wait(lambda: any(matrix.counts.values()))
        assert rt.auto_cruise_enabled and not rt.standby
        (await api.post(AUTO, json={"enabled": False})).raise_for_status()
        await wait(lambda: rt.standby)
        await assert_idle(rt, api, matrix)


async def test_alarm_at_standby_boot_requires_manual_reset(matrix):
    matrix.alarmed = True
    async with serve(matrix.cfg) as (rt, api):
        await wait(lambda: rt.connected and rt.breaker.state == "CIRCUIT_OPEN")
        assert not matrix.writes and not rt.arb.lock.locked()
        assert (await api.get("/health")).json()["breaker"] == "OPEN"
        (await api.post(BASE + "/reset-breaker", json={"reset": True})).raise_for_status()
        await wait(lambda: rt.standby)
        assert matrix.writes == ["reset"]


async def test_restored_autonomous_goal_requires_new_instruction(matrix):
    cfg = matrix.cfg
    store = StateStore(cfg.storage.path)
    await store.open()
    try:
        goal = MacroGoal(skill="target_burst", params={"count": 1})
        saved = await MacroEngine(cfg.rack_id, store).enqueue(
            SlotSnapshot(slot_id=KEYS[0]), goal, "autonomous"
        )
    finally:
        await store.close()
    async with serve(cfg) as (rt, api):
        await wait(lambda: rt.ready)
        restored = rt.macros.get(saved.run_id)
        assert restored.status == "AWAITING_APPROVAL" and not restored.current.intent
        path = MACROS + "/" + saved.run_id
        assert (await api.post(path + "/approve")).status_code == 409
        assert not matrix.writes
        (await api.post(path + "/replan")).raise_for_status()
        await wait(lambda: rt.standby)
        assert restored.status == "COMPLETED" and sum(matrix.counts.values()) == 1


async def test_cruise_withdrawn_while_waiting_for_the_rack_preserves_manual_task(matrix):
    async with serve(matrix.cfg) as (rt, api):
        await wait(lambda: rt.ready)
        async with rt.arb.lock:
            (await api.post(AUTO, json={"enabled": True})).raise_for_status()
            await wait(lambda: bool(rt.arb.gate.waiters))
            (await api.post(AUTO, json={"enabled": False})).raise_for_status()
            assert not rt.arb.queue
            (await api.post(PHONE + "/tasks", json={})).raise_for_status()
        await wait(lambda: rt.standby)
        assert sum(matrix.counts.values()) == matrix.counts[KEYS[0]] == 1
        await assert_idle(rt, api, matrix)
