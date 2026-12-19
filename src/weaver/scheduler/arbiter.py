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


class RackArbiter:
    """One shared execution window per rack. Waiters hold no lock while frozen."""

    _locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def __init__(self, rack_id: str):
        self.lock = self._locks.setdefault(rack_id, asyncio.Lock())
        self.queue: list[tuple[Priority, int, Work]] = []
        self.sequence = itertools.count()
        self.changed = asyncio.Event()
        self.frozen = False

    def freeze(self, value: bool = True) -> None:
        self.frozen = value
        self.changed.set()

    def submit(self, work: Work) -> None:
        heapq.heappush(self.queue, (work.priority, next(self.sequence), work))
        self.changed.set()

    @property
    def ready(self) -> bool:
        return bool(self.queue) and (not self.frozen or self.queue[0][0] == Priority.CRITICAL)

    @asynccontextmanager
    async def window(self) -> AsyncIterator[Work]:
        while True:
            if self.ready:
                async with self.lock:
                    if self.ready:
                        yield heapq.heappop(self.queue)[2]
                        return
            else:
                self.changed.clear()
                await self.changed.wait()
