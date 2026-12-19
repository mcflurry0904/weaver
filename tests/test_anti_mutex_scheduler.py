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
    print("300 steps", len(bursts), "sessions", min(gaps), max(gaps))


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
