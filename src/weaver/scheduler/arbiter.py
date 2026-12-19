import asyncio
import heapq
import itertools
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Literal
from weakref import WeakValueDictionary


class Priority(IntEnum):
    CRITICAL = 0
    HIGH = 1
    NORMAL = 2


def trace_id() -> str:
    return "tr_" + secrets.token_hex(12)


@dataclass(frozen=True)
class Work:
    slot_id: str
    priority: Priority = Priority.NORMAL
    kind: Literal["run_once", "recalibrate", "recover", "reset"] = "run_once"
    policy: Literal["target_grid", "feed_scroll"] | None = None
    source: str = "scheduler"
    trace: str = field(default_factory=trace_id)
    queued_at: float = field(default_factory=time.monotonic)


class _RackGate:
    """同柜入口共享锁和等待顺序，各入口仍只取自己的工作。"""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.changed = asyncio.Event()
        self.sequence = itertools.count()
        self.waiters: dict[int, RackArbiter] = {}

    def first(self, ticket: int) -> bool:
        eligible = ((owner.queue[0][0], n) for n, owner in self.waiters.items() if owner.ready)
        return min(eligible, default=(Priority.NORMAL, -1))[1] == ticket


class RackArbiter:
    """One shared execution window per rack. Waiters hold no lock while frozen."""

    _gates: WeakValueDictionary[str, _RackGate] = WeakValueDictionary()

    def __init__(self, rack_id: str):
        self.gate = self._gates.setdefault(rack_id, _RackGate())
        self.lock = self.gate.lock
        self.queue: list[tuple[Priority, int, Work]] = []
        self.sequence = itertools.count()
        self.changed = asyncio.Event()
        self.frozen = False

    def freeze(self, value: bool = True) -> None:
        self.frozen = value
        self.changed.set()
        self.gate.changed.set()

    def submit(self, work: Work) -> None:
        heapq.heappush(self.queue, (work.priority, next(self.sequence), work))
        self.changed.set()
        self.gate.changed.set()

    @property
    def ready(self) -> bool:
        return bool(self.queue) and (not self.frozen or self.queue[0][0] == Priority.CRITICAL)

    @asynccontextmanager
    async def window(self) -> AsyncIterator[Work]:
        gate = self.gate
        ticket = next(gate.sequence)
        gate.waiters[ticket] = self
        try:
            while True:
                if gate.first(ticket):
                    async with self.lock:
                        if gate.first(ticket):
                            del gate.waiters[ticket]
                            yield heapq.heappop(self.queue)[2]
                            return
                else:
                    gate.changed.clear()
                    await gate.changed.wait()
        finally:
            gate.waiters.pop(ticket, None)
            gate.changed.set()
