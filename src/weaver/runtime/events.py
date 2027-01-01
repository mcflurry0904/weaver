import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

from ..clients.camera import now_ms


class EventHub:
    def __init__(self, rack: str, capacity: int = 64):
        self.rack = rack
        self.capacity = capacity
        self.listeners: dict[asyncio.Queue[str], str | None] = {}
        self.hooks: list[Callable[[str, str | None, dict[str, Any]], None]] = []

    def frame(self, kind: str, slot: str | None, data: dict[str, Any]) -> str:
        event = dict(type=kind, rack_id=self.rack, slot_id=slot, ts_ms=now_ms(), payload=data)
        return f"event: {kind}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"

    def emit(self, kind: str, slot: str | None, data: dict[str, Any]) -> None:
        for hook in tuple(self.hooks):
            try:
                hook(kind, slot, data)
            except Exception:
                pass
        if not self.listeners:
            return
        item = self.frame(kind, slot, data)
        for q, wanted in tuple(self.listeners.items()):
            if wanted and slot and slot != wanted:
                continue
            if q.full():
                if kind in ("slot.telemetry", "gantry.updated", "sentry.updated"):
                    continue
                del self.listeners[q]
                while not q.empty():
                    q.get_nowait()
                q.put_nowait("")
            else:
                q.put_nowait(item)

    async def stream(
        self, slot: str | None, snapshot: Callable[[], dict[str, Any]], heartbeat: float = 15
    ) -> AsyncIterator[str]:
        q: asyncio.Queue[str] = asyncio.Queue(self.capacity)
        self.listeners[q] = slot
        try:
            yield self.frame("snapshot", slot, snapshot())
            while True:
                try:
                    item = await asyncio.wait_for(q.get(), heartbeat)
                    if not item:
                        return
                    yield item
                except TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            self.listeners.pop(q, None)

    def close(self) -> None:
        for q in list(self.listeners):
            while not q.empty():
                q.get_nowait()
            if not q.full():
                q.put_nowait("")
        self.listeners.clear()
