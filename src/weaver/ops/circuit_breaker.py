import asyncio
from collections.abc import Callable
from enum import StrEnum

import httpx

from ..clients.gateway import Alarm, GatewayClient, GatewayError
from ..config import BreakerConfig
from ..scheduler.arbiter import RackArbiter, trace_id
from ..storage.store import StateStore


class CircuitState(StrEnum):
    CLOSED = "CLOSED"
    RECOVERING = "RECOVERING"
    CIRCUIT_OPEN = "CIRCUIT_OPEN"
    OPEN = CIRCUIT_OPEN


class AlarmCircuitBreaker:
    def __init__(
        self, cfg: BreakerConfig, gw: GatewayClient, arbiter: RackArbiter, store: StateStore
    ):
        self.cfg = cfg
        self.gw = gw
        self.arb = arbiter
        self.store = store
        self.paused = False
        self.state = CircuitState.CLOSED
        self.lock = asyncio.Lock()
        self.generation = 0

    async def persist(self) -> None:
        await self.store.save_rack(self.gw.rack, self.paused, self.state)

    async def restore(self) -> None:
        self.paused, state = await self.store.rack(self.gw.rack)
        if state != CircuitState.CLOSED:
            self.state = CircuitState.CIRCUIT_OPEN
            self.arb.freeze()
            self.gw.trip(Alarm("CIRCUIT_OPEN", trace_id(), "manual release required"))

    def freeze(self, alarm: Alarm) -> None:
        self.generation += 1
        self.arb.freeze()
        self.gw.trip(alarm)
        if self.state == CircuitState.CLOSED:
            self.state = CircuitState.RECOVERING

    async def recover(
        self,
        *,
        manual: bool = False,
        reset: bool = True,
        can_recover: Callable[[], bool] | None = None,
    ) -> bool:
        async with self.lock:
            if manual and self.state != CircuitState.CIRCUIT_OPEN:
                return False
            if not manual and self.state != CircuitState.RECOVERING:
                return self.state == CircuitState.CLOSED
            self.arb.freeze()
            self.state = CircuitState.RECOVERING
            await self.persist()
            alarm = self.gw.alarm
            key = alarm.trace_id if alarm else trace_id()
            await self.store.log(
                self.gw.rack, None, key, "breaker.frozen", reason=str(alarm), manual=manual
            )
            # 待命时只锁定本地，避免替正在使用网关的外部操作员复位。
            if can_recover is not None and not can_recover():
                self.state = CircuitState.CIRCUIT_OPEN
                await self.persist()
                return False
            # CRITICAL owns the same window as business work. No queued task may bypass the latch.
            async with self.arb.lock:
                for i in range(1 if manual else min(2, self.cfg.max_reset_attempts)):
                    if not manual:
                        await asyncio.sleep(self.cfg.backoff_ms * 2**i / 1000)
                    if self.state != CircuitState.RECOVERING:
                        return False
                    if can_recover is not None and not can_recover():
                        break
                    generation = self.generation
                    trace = trace_id()
                    try:
                        if reset:
                            await self.gw.reset(trace, home=False)
                        status = await self.gw.status(trace)
                        if (
                            status["state"] != "idle"
                            or status["z_is_down"]
                            or generation != self.generation
                        ):
                            raise ValueError("unsafe reset acknowledgement")
                    except (GatewayError, httpx.HTTPError, ValueError, KeyError) as exc:
                        await self.store.log(
                            self.gw.rack,
                            None,
                            trace,
                            "reset.failed",
                            alarm_trace_id=key,
                            attempt=i + 1,
                            reason=str(exc),
                        )
                        continue
                    self.state = CircuitState.CLOSED
                    self.gw.rearm()
                    self.arb.freeze(False)
                    await self.persist()
                    await self.store.log(
                        self.gw.rack,
                        None,
                        trace,
                        "breaker.closed",
                        alarm_trace_id=key,
                        attempt=i + 1,
                    )
                    return True
            self.state = CircuitState.CIRCUIT_OPEN
            await self.persist()
            await self.store.log(self.gw.rack, None, key, "CIRCUIT_OPEN")
            return False
