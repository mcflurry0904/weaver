import pytest
from test_runner_e2e_mock import rack as rack

from weaver.macros.engine import Conflict, MacroEngine
from weaver.macros.models import MacroGoal
from weaver.macros.review import EngagePolicy
from weaver.macros.skills import RuleParser, registry
from weaver.models import ScreenObservation
from weaver.runtime.orchestrator import MultiSlotOrchestrator
from weaver.scheduler.arbiter import Work


@pytest.fixture
async def cabinet(rack, tmp_path):
    rack.cfg.scheduler.burst_min = rack.cfg.scheduler.burst_max = 7
    rack.cfg.storage.path = tmp_path / "store.db"
    rt = MultiSlotOrchestrator(rack.cfg)
    await rt.store.open()
    await rt._connect()
    rt.power_checked = True
    yield rt, rt.macros, rt.slots["phone_01"].data
    await rt.close()


async def tick(rt):
    rt._schedule()
    assert rt.arb.ready
    async with rt.arb.window() as work:
        assert rt._allowed(work)
        rt.current = work
        await rt._execute(work, False, 0)
        rt.current = None


async def test_two_grants_and_reject(cabinet, rack):
    rt, m, s = cabinet
    r = await m.enqueue(s, MacroGoal(skill="target_burst"))
    await tick(rt)
    assert r.status == "AWAITING_APPROVAL" and r.current.overlay_url and not rack.taps
    assert not rt.arb.lock.locked() and not rt._allowed(Work(s.slot_id))
    rt._schedule()
    assert not rt.arb.ready
    previous = r.current.trace_id
    await m.decide(r.run_id, "replan")
    await tick(rt)
    with pytest.raises(Conflict):
        await m.decide(r.run_id, "approve", previous)
    await m.decide(r.run_id, "approve")
    rack.center = (160, 405)
    await tick(rt)
    assert not rack.taps and r.status == "AWAITING_APPROVAL"
    await m.decide(r.run_id, "approve")
    await tick(rt)
    assert rack.count == 1 and r.completed == 1
    await tick(rt)
    await m.decide(r.run_id, "reject")
    assert r.status == "REJECTED" and r.steps[-1].status == "CANCELLED"
    assert (await rt.store.macro_runs(rt.rack, r.run_id))[0] == r
    assert len(r.decisions) == 4
    with pytest.raises(Conflict):
        m.get(r.run_id)


async def test_assisted_to_auto(cabinet, rack):
    rt, m, s = cabinet
    r = await m.enqueue(s, MacroGoal(skill="target_burst"))
    await tick(rt)
    await m.mode(r.run_id, "hitl_assisted")
    assert r.status == "AWAITING_APPROVAL"
    await m.decide(r.run_id, "approve")
    await tick(rt)
    await tick(rt)
    await m.mode(r.run_id, "autonomous")
    await tick(rt)
    assert rack.count == 3 and r.status == "COMPLETED"
    cal = await m.enqueue(s, MacroGoal(skill="recalibrate_slot"), "hitl_assisted")
    await tick(rt)
    assert cal.current.intent["type"] == "recalibrate" and not rack.patches
    await m.decide(cal.run_id, "approve")
    await tick(rt)
    assert len(rack.patches) == 1 and cal.status == "COMPLETED"


async def test_stricter_policy_takes_effect_before_contact(cabinet, rack, monkeypatch):
    rt, engine, slot = cabinet
    run = await engine.enqueue(slot, MacroGoal(skill="target_burst"), "autonomous")
    original = rt.gw.slots

    async def check(trace):
        slots = await original(trace)
        if run.current.intent:
            await engine.mode(run.run_id, "step_by_step")
        return slots

    monkeypatch.setattr(rt.gw, "slots", check)
    await tick(rt)
    assert run.status == "AWAITING_APPROVAL" and not rack.taps


async def test_cancelled_drift_does_not_restart(cabinet, monkeypatch):
    from weaver.loop.runner import DriftDetected

    rt, engine, slot = cabinet
    run = await engine.enqueue(slot, MacroGoal(skill="target_burst"))

    async def cancel(trace, cal):
        await engine.decide(run.run_id, "cancel")
        raise DriftDetected()

    monkeypatch.setattr(rt._runner(Work(slot.slot_id)), "run_managed", cancel)
    await tick(rt)
    assert run.status == "CANCELLED" and not await rt.store.macro_runs(rt.rack)


async def test_feed_and_uncertain(cabinet, rack):
    rt, m, s = cabinet
    rack.cfg.policy = s.cartridge_id = "feed_scroll"
    r = await m.enqueue(s, MacroGoal(skill="feed_browse_engage", params={"count": 1}))
    await tick(rt)
    assert r.current.intent["type"] == "swipe"
    await m.decide(r.run_id, "approve")
    await tick(rt)
    assert rack.offset and r.completed == 1
    await tick(rt)
    assert r.current.intent["type"] == "tap"
    await m.decide(r.run_id, "cancel")
    rack.cfg.policy = "target_grid"
    r = await m.enqueue(s, MacroGoal(skill="feed_browse_engage"), "hitl_assisted")
    await tick(rt)
    assert r.status == "AWAITING_APPROVAL" and r.current.intent is None
    with pytest.raises(Conflict):
        await m.decide(r.run_id, "approve")
    import numpy as np

    a = ScreenObservation(np.zeros((10, 10, 3), np.uint8), 1)
    assert EngagePolicy().decide(a, rack.slot) is None and not EngagePolicy().verify(a, a)


async def test_restore(cabinet, rack):
    rt, m, s = cabinet
    a = await m.enqueue(s, MacroGoal(skill="target_burst"))
    b = await m.enqueue(s, MacroGoal(skill="target_burst"))
    with pytest.raises(Conflict):
        await m.reorder([a.run_id])
    await tick(rt)
    with pytest.raises(Conflict):
        await m.reorder([b.run_id, a.run_id])
    await m.decide(a.run_id, "approve")
    b.transition("RUNNING")
    await m.save(b)
    other = MacroEngine(rt.rack, rt.store)
    await other.restore()
    assert other.get(a.run_id).status == "AWAITING_APPROVAL"
    assert (await rt.store.macro_runs(rt.rack, b.run_id))[0].status == "FAILED"
    assert not rack.taps


async def test_templates():
    parser = RuleParser()
    for text in ("重标定", "连击 3 次靶心", "浏览信息流2屏并互动"):
        goal = await parser.parse(text)
        assert registry.validate(goal).template()["parameters"]["type"] == "object"
    with pytest.raises(ValueError):
        await parser.parse("???")
    with pytest.raises(ValueError):
        registry.validate(goal, "magic_cloth")
    with pytest.raises(ValueError):
        registry.register(registry.skills[goal.skill])
