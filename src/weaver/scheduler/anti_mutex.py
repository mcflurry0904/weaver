import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

from ..config import SchedulerConfig
from ..models import SlotState
from .arbiter import Work
from .fsm import SlotStateMachine

T = TypeVar("T")


class AntiMutexScheduler:
    """Only logical tasks wait in the queue. Each grant buys one new observation."""

    def __init__(self, config: SchedulerConfig, slots: dict[str, SlotStateMachine]):
        self.cfg = config
        self.slots = slots
        self.random = random.Random(config.seed)
        self.current: str | None = None
        self.remaining = 0
        self.last: str | None = None
        self.turns: dict[str, int] = {}
        self.turn = 0
        self.expired_count = 0

    @property
    def active(self) -> list[str]:
        return [k for k, s in self.slots.items() if s.active]

    def refill(self, now: int) -> None:
        for s in self.slots.values():
            s.refresh(now)
        if self.current is not None and not self.slots[self.current].active:
            self.current = None
            self.remaining = 0
        count = len(self.active)
        if count >= self.cfg.min_active:
            return
        wanted = self.random.randint(self.cfg.min_active, self.cfg.max_active)
        idle = sorted(k for k, s in self.slots.items() if s.data.state == SlotState.IDLE)
        self.random.shuffle(idle)
        # Give unserved and least recently served slots the first chance.
        idle.sort(key=lambda k: self.turns.get(k, -1))
        for k in idle[: wanted - count]:
            self.slots[k].active = True
            self.slots[k].refresh(now)

    def next(self, now: int) -> Work | None:
        self.refill(now)
        keys = sorted(self.active)
        if not keys:
            return None
        if self.current not in keys or self.remaining == 0:
            self.random.shuffle(keys)
            self.current = min(keys, key=lambda k: (k == self.last, self.turns.get(k, -1)))
            self.remaining = self.random.randint(self.cfg.burst_min, self.cfg.burst_max)
        return Work(self.current)

    def finish(self, key: str, now: int, success: bool) -> None:
        self.turn += 1
        self.turns[key] = self.turn
        if key == self.current:
            self.remaining -= 1
        if not success or (key == self.current and self.remaining <= 0):
            self.slots[key].cooldown(now + self.cfg.cooldown_ms, now)
            if self.current == key:
                self.current = None
                self.remaining = 0
        self.refill(now)

    def switch_ms(self, key: str, distance_mm: float) -> float:
        if self.last is None or self.last == key:
            return 0
        floor = max(self.cfg.switch_floor_ms, 1000 * distance_mm / self.cfg.rapid_mm_s)
        return floor + 1 + self.random.triangular(0, self.cfg.jitter_ms, self.cfg.jitter_ms * 0.25)

    async def dispatch(
        self, work: Work, now: float, observe_and_decide: Callable[[bool], Awaitable[T]]
    ) -> T:
        # An expired task retains its requested policy, never an image or a pixel.
        expired = (now - work.queued_at) * 1000 > self.cfg.max_intent_age_ms
        self.expired_count += int(expired)
        self.last = work.slot_id
        return await observe_and_decide(expired)
