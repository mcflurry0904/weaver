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
    kind: Literal["run_once", "recalibrate", "recover", "reset", "sweep"] = "run_once"
    policy: Literal["target_grid", "feed_scroll"] | None = None
    source: str = "scheduler"
    trace: str = field(default_factory=trace_id)
    queued_at: float = field(default_factory=time.monotonic)
    run_id: str | None = None

    @property
    def automatic(self) -> bool:
        # 哨兵主动发现的变化属于巡航，操作员点击的全景巡检是显式指令。
        return self.run_id is None and self.source != "api" and self.kind != "sweep"


class WorkWithdrawn(Exception):
    """等待原子窗口期间，排队的巡航已撤销。"""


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

    _gates: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, str], _RackGate] = (
        WeakValueDictionary()
    )

    def __init__(self, rack_id: str):
        self.rack_id = rack_id
        self._gate: _RackGate | None = None
        self.queue: list[tuple[Priority, int, Work]] = []
        self.sequence = itertools.count()
        self.changed = asyncio.Event()
        self.frozen = False

    @property
    def gate(self) -> _RackGate:
        # CLI 可以在 uvicorn 创建事件循环之前构造服务，首次异步使用时才绑定。
        if self._gate is None:
            key = (asyncio.get_running_loop(), self.rack_id)
            self._gate = self._gates.setdefault(key, _RackGate())
        return self._gate

    @property
    def lock(self) -> asyncio.Lock:
        return self.gate.lock

    def freeze(self, value: bool = True) -> None:
        self.frozen = value
        self.changed.set()
        if self._gate is not None:
            self._gate.changed.set()

    def submit(self, work: Work) -> None:
        heapq.heappush(self.queue, (work.priority, next(self.sequence), work))
        self.changed.set()
        if self._gate is not None:
            self._gate.changed.set()

    def discard_automatic(self) -> None:
        self.queue = [item for item in self.queue if not item[2].automatic]
        heapq.heapify(self.queue)
        self.changed.set()
        if self._gate is not None:
            self._gate.changed.set()

    @property
    def ready(self) -> bool:
        return bool(self.queue) and (not self.frozen or self.queue[0][0] == Priority.CRITICAL)

    @asynccontextmanager
    async def window(self, *, expected: Work | None = None) -> AsyncIterator[Work]:
        gate = self.gate
        ticket = next(gate.sequence)
        gate.waiters[ticket] = self
        try:
            while True:
                if expected is not None and (not self.queue or self.queue[0][2] != expected):
                    raise WorkWithdrawn
                if gate.first(ticket):
                    async with self.lock:
                        if expected is not None and (
                            not self.queue or self.queue[0][2] != expected
                        ):
                            raise WorkWithdrawn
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
