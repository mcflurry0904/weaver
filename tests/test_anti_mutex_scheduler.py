from itertools import groupby

from weaver.config import SchedulerConfig
from weaver.models import SlotSnapshot
from weaver.scheduler.anti_mutex import AntiMutexScheduler
from weaver.scheduler.arbiter import Work
from weaver.scheduler.fsm import SlotStateMachine


def make():
    slots = {str(i): SlotStateMachine(SlotSnapshot(slot_id=str(i))) for i in range(8)}
    return AntiMutexScheduler(SchedulerConfig(seed=117), slots)


async def test_seeded_timeline():
    async def simulate():
        s = make()
        timeline = []
        gaps = []
        now = 0

        async def fresh(expired):
            return not expired

        for _ in range(300):
            w = s.next(now)
            assert 2 <= len(s.active) <= 3
            key = w.slot_id
            timeline.append(key)
            delay = s.switch_ms(key, 150)
            if s.last is not None and key != s.last:
                assert delay > 500
                gaps.append(round(delay))
            else:
                assert delay == 0
            assert await s.dispatch(w, w.queued_at, fresh)
            now += 1000 + int(delay)
            s.finish(key, now, True)
        return timeline, gaps

    timeline, gaps = await simulate()
    assert (timeline, gaps) == await simulate()
    assert len(set(timeline)) == 8
    bursts = [len(list(group)) for _, group in groupby(timeline)]
    assert set(bursts[:-1]) == {2, 3, 4}
    assert len(set(gaps)) > 50 and max(gaps) - min(gaps) > 300
    print(
        "300 步，完整会话分布",
        {n: bursts[:-1].count(n) for n in range(2, 5)},
        "末段",
        bursts[-1],
        "切换间隔毫秒",
        min(gaps),
        max(gaps),
        "不同间隔",
        len(set(gaps)),
    )


async def test_expired_task_has_no_coordinates():
    s = make()
    observed = []

    async def observe(expired):
        observed.append(expired)
        return (110, 220)

    w = Work("1", queued_at=0)
    assert await s.dispatch(w, 2.001, observe) == (110, 220)
    assert observed == [True] and not hasattr(w, "pixel_xy")
    for fsm in s.slots.values():
        fsm.pause(True, 0)
    assert s.next(0) is None
    s.slots["1"].pause(False, 1)
    assert s.next(1).slot_id == "1"
    s.finish("1", 1, False)
    assert s.next(2) is None


async def test_grant_boundary_and_interrupted_burst():
    sched = make()
    w = Work("3", queued_at=0)
    calls = []

    async def observe(expired):
        calls.append(expired)

    for t in (1.999, 2, 2.001):
        await sched.dispatch(w, t, observe)
    assert calls == [False, False, True] and sched.expired_count == 1
    key = sched.next(0).slot_id
    sched.slots[key].pause(True, 1)
    sched.refill(1)
    assert sched.remaining == 0 and key not in sched.active and len(sched.active) >= 2
    assert sched.next(2).slot_id != key


def test_seed_independent_of_roster_order():
    a, b = make(), make()
    b.slots = dict(reversed(list(b.slots.items())))
    for now in range(0, 100000, 1000):
        key = a.next(now).slot_id
        assert b.next(now).slot_id == key
        for sched in (a, b):
            sched.last = key
            sched.finish(key, now, True)
    assert set(a.turns) == set(a.slots)
