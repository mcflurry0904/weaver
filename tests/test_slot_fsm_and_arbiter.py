import asyncio

import pytest

from weaver.models import SlotSnapshot, SlotState
from weaver.scheduler.arbiter import Priority, RackArbiter, Work
from weaver.scheduler.fsm import SlotStateMachine


def test_inhibits_and_isolation():
    a, b = [SlotStateMachine(SlotSnapshot(slot_id=k), 2) for k in "ab"]
    a.pause(True, 1)
    a.thermal(True, 2)
    assert a.data.state == SlotState.THERMAL_THROTTLE
    a.thermal(False, 3)
    assert a.data.state == SlotState.PAUSED
    a.pause(False, 3)
    a.active = True
    assert a.refresh(4) == SlotState.ACTIVE_SESSION
    a.cooldown(21, 5)
    assert a.refresh(20) == SlotState.COOLDOWN
    a.mark_drift(21)
    a.finish(False, 22, calibration=True)
    assert a.data.state == SlotState.CALIBRATION_DRIFT
    a.finish(False, 23, calibration=True)
    assert a.data.state == SlotState.FAULTED
    assert b.refresh(24) == SlotState.IDLE
    a.finish(True, 25, calibration=True)
    a.finish(True, 26)
    assert a.data.completed == 1 and a.data.state == SlotState.IDLE


async def test_priority_and_freeze():
    arb = RackArbiter("rack")
    seen = []

    async def next_task():
        async with arb.window() as task:
            seen.append(task.slot_id)

    arb.submit(Work("first"))
    arb.submit(Work("next"))
    async with arb.window() as task:
        assert task.slot_id == "first"
        waiter = asyncio.create_task(next_task())
        await asyncio.sleep(0)
        arb.submit(Work("high", Priority.HIGH))
        arb.freeze()
    await asyncio.sleep(0)
    assert not seen
    arb.submit(Work("alarm", Priority.CRITICAL))
    await asyncio.wait_for(waiter, 1)
    assert not arb.ready
    arb.freeze(False)
    await asyncio.gather(next_task(), next_task())
    assert seen == ["alarm", "high", "next"]


async def test_lock_shared_and_cancel_safe():
    a, b, c = RackArbiter("A"), RackArbiter("A"), RackArbiter("B")
    assert a.lock is b.lock and c.lock is not a.lock
    count = 0

    async def operate(arb):
        nonlocal count
        arb.submit(Work("s"))
        async with arb.window():
            count += 1
            await asyncio.sleep(0)
            assert count == 1
            count -= 1

    await asyncio.gather(*(operate(arb) for arb in [a, b] * 12))
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01), a.window():
            pytest.fail("empty")


def test_repeated_failure_stays_local_until_calibrated():
    with pytest.raises(ValueError):
        SlotStateMachine(SlotSnapshot(slot_id="bad"), 0)
    a, b = [SlotStateMachine(SlotSnapshot(slot_id=k)) for k in "ab"]
    for i in range(3):
        a.finish(False, i)
        b.finish(True, i)
    assert a.blocked and b.data.completed == 3 and not b.blocked
    a.finish(False, 4, calibration=True)
    a.thermal(True, 5)
    a.thermal(False, 6)
    assert a.data.state == SlotState.FAULTED
    a.finish(True, 7, calibration=True)
    assert a.data.state == SlotState.IDLE


async def test_cross_entry_priority_and_cancel():
    owners = [RackArbiter("same") for _ in range(4)]
    seen = []

    async def take(arb):
        async with arb.window() as item:
            seen.append(item.slot_id)

    async with owners[0].lock:
        jobs = []
        for i, priority in enumerate(
            [Priority.NORMAL, Priority.HIGH, Priority.CRITICAL, Priority.HIGH]
        ):
            owners[i].submit(Work(str(i), priority))
            jobs.append(asyncio.create_task(take(owners[i])))
            await asyncio.sleep(0)
        jobs[1].cancel()
    await asyncio.wait_for(asyncio.gather(*jobs, return_exceptions=True), 1)
    assert seen == ["2", "3", "0"]
    assert not owners[0].gate.waiters
