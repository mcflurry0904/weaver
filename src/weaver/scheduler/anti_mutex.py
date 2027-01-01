import math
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

    def _starve_span(self) -> int:
        return max(len(self.slots) * self.cfg.burst_max, 1)

    def _slot_bucket(self, key: str) -> int:
        # 粗粒度三档分桶，保持随机洗牌顺序，避免严格 LRU 变成机械轮流接力。
        if key not in self.turns:
            return 0
        if self.turn - self.turns[key] >= self._starve_span():
            return 1
        return 2

    def _sample_cooldown_ms(self) -> int:
        lo = float(self.cfg.cooldown_ms)
        hi = (
            float(self.cfg.cooldown_max_ms)
            if self.cfg.cooldown_max_ms is not None
            else round(lo * 2.6)
        )
        if hi <= lo:
            return round(lo)
        if self.random.random() < 0.45:
            return round(self.random.uniform(lo, lo + 0.35 * (hi - lo)))
        return round(self.random.triangular(lo + 0.45 * (hi - lo), hi, lo + 0.68 * (hi - lo)))

    def refill(self, now: int, excluded: set[str] | None = None) -> None:
        for key, s in self.slots.items():
            if excluded and key in excluded:
                s.active = False
            s.refresh(now)
        if self.current is not None and not self.slots[self.current].active:
            self.current = None
            self.remaining = 0
        count = len(self.active)
        if count >= self.cfg.min_active:
            return
        wanted = self.random.randint(self.cfg.min_active, self.cfg.max_active)
        idle = sorted(
            k
            for k, s in self.slots.items()
            if s.data.state == SlotState.IDLE
            and s.data.patrol_enabled
            and (not excluded or k not in excluded)
        )
        self.random.shuffle(idle)
        # 未服务槽位优先首轮覆盖，久未服务槽位防饿死，其余保持随机顺序。
        idle.sort(key=self._slot_bucket)
        for k in idle[: wanted - count]:
            self.slots[k].active = True
            self.slots[k].refresh(now)

    def prefer(self, key: str, now: int) -> None:
        """显式宏也消耗会话预算。预览不扣次数。"""
        if self.current == key and self.remaining:
            return
        if key not in self.active and len(self.active) >= self.cfg.max_active:
            previous = self.slots[self.active[-1]]
            previous.active = False
            previous.refresh(now)
        self.slots[key].active = True
        self.slots[key].refresh(now)
        self.current = key
        self.remaining = self.random.randint(self.cfg.burst_min, self.cfg.burst_max)

    def next(self, now: int, excluded: set[str] | None = None) -> Work | None:
        self.refill(now, excluded)
        keys = sorted(self.active)
        if not keys:
            return None
        if self.current not in keys or self.remaining == 0:
            self.random.shuffle(keys)
            starve_span = self._starve_span()
            self.current = min(
                keys,
                key=lambda k: (
                    k == self.last,
                    k in self.turns,
                    (self.turn - self.turns[k]) < starve_span if k in self.turns else False,
                ),
            )
            self.remaining = self.random.randint(self.cfg.burst_min, self.cfg.burst_max)
        return Work(self.current)

    def finish(self, key: str, now: int, success: bool, *, refill: bool = True) -> None:
        self.turn += 1
        self.turns[key] = self.turn
        if key == self.current:
            self.remaining -= 1
        if not success or (key == self.current and self.remaining <= 0):
            self.slots[key].cooldown(now + self._sample_cooldown_ms(), now)
            if self.current == key:
                self.current = None
                self.remaining = 0
        if refill:
            self.refill(now)

    def intra_burst_ms(self, key: str) -> float:
        if (
            self.last is None
            or self.last != key
            or self.cfg.intra_burst_median_ms <= 0
            or self.cfg.intra_burst_max_ms <= 0
        ):
            return 0.0
        raw = self.cfg.intra_burst_median_ms * math.exp(
            self.random.gauss(0.0, self.cfg.intra_burst_sigma)
        )
        return min(self.cfg.intra_burst_max_ms, max(self.cfg.intra_burst_min_ms, raw))

    def switch_ms(self, key: str, distance_mm: float = 0.0) -> float:
        _ = distance_mm
        if self.last is None or self.last == key:
            return 0
        # 与物理行程解耦，采用多模态重尾分布，保留自然快速切槽与偶发长停顿。
        floor = float(self.cfg.switch_floor_ms)
        span = float(self.cfg.jitter_ms)
        u = self.random.random()
        if u < 0.35:
            jitter = span * self.random.uniform(0.0, 0.14)
        elif u < 0.80:
            jitter = span * self.random.triangular(0.28, 0.85, 0.48)
        else:
            tail = min(2.1, max(0.75, math.exp(self.random.gauss(0.15, 0.45))))
            jitter = span * tail
        return floor + 1.0 + jitter

    async def dispatch(
        self, work: Work, now: float, observe_and_decide: Callable[[bool], Awaitable[T]]
    ) -> T:
        # An expired task retains its requested policy, never an image or a pixel.
        expired = (now - work.queued_at) * 1000 > self.cfg.max_intent_age_ms
        self.expired_count += int(expired)
        self.last = work.slot_id
        return await observe_and_decide(expired)
