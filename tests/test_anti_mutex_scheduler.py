import math
from collections import Counter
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

        for _ in range(600):
            w = s.next(now)
            assert len(s.active) == 2
            key = w.slot_id
            timeline.append(key)
            delay = s.switch_ms(key, 150)
            if s.last is not None and key != s.last:
                assert delay > 500
                gaps.append(round(delay))
            else:
                assert delay == 0
            assert await s.dispatch(w, w.queued_at, fresh)
            now += 1500 + int(delay)
            s.finish(key, now, True)
        return timeline, gaps

    timeline, gaps = await simulate()
    assert (timeline, gaps) == await simulate()
    assert len(set(timeline)) == 8
    bursts = [len(list(group)) for _, group in groupby(timeline)]
    assert set(bursts[:-1]) == {4, 5, 6, 7}
    assert len(set(gaps)) > 50 and max(gaps) - min(gaps) > 1500
    print(
        "600 步，完整会话分布",
        {n: bursts[:-1].count(n) for n in range(4, 8)},
        "末段",
        bursts[-1],
        "切换间隔毫秒",
        min(gaps),
        max(gaps),
        "不同间隔",
        len(set(gaps)),
    )


async def test_burst_stats_entropy_and_multimodal_backoff():
    s = make()
    timeline = []
    now = 0

    async def fresh(expired):
        return not expired

    for _ in range(800):
        w = s.next(now)
        key = w.slot_id
        timeline.append(key)
        delay = s.switch_ms(key, 120)
        assert await s.dispatch(w, w.queued_at, fresh)
        now += 1800 + int(delay)
        s.finish(key, now, True)

    bursts = [len(list(group)) for _, group in groupby(timeline)][:-1]
    mean_burst = sum(bursts) / len(bursts)
    assert 4.0 <= mean_burst <= 7.0

    # 检查跨槽切换顺序熵：打破严格 8 槽循环接力棒。
    slot_order = [k for k, _ in groupby(timeline)]
    transitions = Counter(zip(slot_order, slot_order[1:], strict=False))
    total = sum(transitions.values())
    entropy = -sum((c / total) * math.log2(c / total) for c in transitions.values())
    assert entropy > 2.5

    # 验证多模态重尾切换退避与物理距离解耦。
    probe = make()
    probe.last = "0"
    distances = [50.0 + (i % 9) * 50.0 for i in range(400)]
    delays = [probe.switch_ms("1", d) for d in distances]
    assert any(d < 1000.0 for d in delays)
    assert any(d > 2500.0 for d in delays)
    mean_x = sum(distances) / len(distances)
    mean_y = sum(delays) / len(delays)
    cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(distances, delays, strict=True))
    var_x = sum((x - mean_x) ** 2 for x in distances)
    var_y = sum((y - mean_y) ** 2 for y in delays)
    corr = cov / math.sqrt(var_x * var_y)
    assert abs(corr) < 0.15

    # 验证同槽突发内对数正态阅读间隔。
    intra = [probe.intra_burst_ms("0") for _ in range(200)]
    assert all(280.0 <= ms <= 1850.0 for ms in intra)
    assert len(set(round(ms, 1) for ms in intra)) > 50
    assert probe.intra_burst_ms("1") == 0.0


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
