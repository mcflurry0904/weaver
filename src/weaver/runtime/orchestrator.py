import asyncio
import heapq
import json
import logging
import math
import time
from typing import Any

import httpx

from ..clients.camera import CameraClient, now_ms
from ..clients.gateway import Alarm, Event, GatewayClient
from ..config import WeaverConfig
from ..loop.runner import DriftDetected, SeeDecideActRunner
from ..models import PowerReading, Slot, SlotSnapshot
from ..ops.circuit_breaker import AlarmCircuitBreaker, CircuitState
from ..ops.power_thermal import PowerThermalGuard
from ..scheduler.anti_mutex import AntiMutexScheduler
from ..scheduler.arbiter import Priority, RackArbiter, Work, trace_id
from ..scheduler.fsm import SlotStateMachine
from ..storage.store import StateStore
from ..vision.calibrator import DriftCalibrator, OrientationAnomaly

logger = logging.getLogger(__name__)


class MultiSlotOrchestrator:
    def __init__(self, cfg: WeaverConfig):
        self.cfg = cfg
        self.rack = cfg.rack_id
        self.store = StateStore(cfg.storage.path)
        self.http = httpx.AsyncClient(timeout=30, trust_env=False)
        self.gw = GatewayClient(cfg, self.http)
        self.gw.before_motion = self._permit
        self.arb = RackArbiter(self.rack)
        self.arb.freeze()
        self.breaker = AlarmCircuitBreaker(cfg.circuit_breaker, self.gw, self.arb, self.store)
        self.slots: dict[str, SlotStateMachine] = {}
        self.geometry: dict[str, Slot] = {}
        self.scheduler = AntiMutexScheduler(cfg.scheduler, self.slots)
        self.power = PowerThermalGuard(cfg.power_thermal, self.slots, self.gw, self.store)
        self.calibrator = DriftCalibrator(cfg)
        self.watcher = self.calibrator.watcher
        self.runners: dict[tuple[str, str], SeeDecideActRunner] = {}
        self.connected = False
        self.current: Work | None = None
        self.tasks: list[asyncio.Task[None]] = []
        self.reset_needed = asyncio.Event()
        self.telemetry = asyncio.Event()
        self.pending: dict[str, Work] = {}
        self.last_power_ms: int | None = None
        self.last_ws_power = 0.0
        self.power_checked = False
        self.fatal = False
        self._last_healthy_slot: str | None = None

    def _invalidate_surveys(self) -> None:
        self._last_healthy_slot = None
        self.calibrator.active_slot_id = None
        for runner in self.runners.values():
            runner.invalidate_survey()

    async def start(self) -> None:
        await self.store.open()
        await self.breaker.restore()
        self.tasks = [
            asyncio.create_task(fn())
            for fn in (self._listen, self._energy, self._recovery, self._worker)
        ]
        for task in self.tasks:
            task.add_done_callback(self._supervise)

    def _supervise(self, task: asyncio.Task[None]) -> None:
        if task.cancelled() or self.fatal:
            return
        self.fatal = True
        self.connected = False
        self.arb.freeze()
        self.gw.trip(Alarm("SERVICE_FAILURE", trace_id(), str(task.exception())))
        logger.error("rack worker stopped", exc_info=task.exception())
        for other in self.tasks:
            other.cancel()

    async def close(self) -> None:
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.http.aclose()
        await self.store.close()

    @property
    def ready(self) -> bool:
        return (
            self.connected
            and self.power_checked
            and not self.fatal
            and not self.arb.frozen
            and not self.breaker.paused
            and not self.gw.stopped.is_set()
        )

    def status(self) -> dict[str, Any]:
        return dict(
            rack_id=self.rack,
            connected=self.connected,
            paused=self.breaker.paused,
            breaker=self.breaker.state,
            active=self.scheduler.active,
            slot_policies={k: self.cfg.scheduler.policies.get(k, self.cfg.policy) for k in self.slots},
            charging_limit=self.cfg.power_thermal.max_concurrent_charging,
            ready=self.ready,
            running_slot=self.current.slot_id if self.current else None,
            expired_count=self.scheduler.expired_count,
            queue_length=len(self.arb.queue),
            queue=[
                dict(slot_id=w.slot_id, priority=p.name, kind=w.kind, trace_id=w.trace)
                for p, _, w in sorted(self.arb.queue)[:20]
            ],
            running=self.current.trace if self.current else None,
            power_supported=self.gw.power_supported,
            last_power_ms=self.last_power_ms,
            fatal=self.fatal,
        )

    def _allowed(self, work: Work) -> bool:
        fsm = self.slots.get(work.slot_id)
        if fsm is None:
            return False
        s = fsm.data
        return (
            self.ready
            and not s.paused
            and not s.hot
            and (
                work.kind == "recalibrate"
                or (not s.faulted and (not s.drift or work.kind == "recover"))
            )
        )

    def _permit(self) -> None:
        if not self.current or not self._allowed(self.current):
            raise RuntimeError("rack or slot inhibited")

    def alarm(self, exc: Alarm) -> None:
        if exc.code == "WS_LOST" or self.breaker.state == CircuitState.CIRCUIT_OPEN:
            return
        self._invalidate_surveys()
        self.breaker.freeze(exc)
        self.reset_needed.set()

    async def _recovery(self) -> None:
        while True:
            await self.reset_needed.wait()
            self.reset_needed.clear()
            await self.breaker.recover()
            if not self.connected:
                self.arb.freeze()
            self.telemetry.set()

    async def _connect(self) -> None:
        trace = trace_id()
        status = await self.gw.status(trace)
        geometry = await self.gw.slots(trace)
        removed = set(self.slots) - set(geometry)
        if removed:
            for k in removed:
                self.slots.pop(k, None)
                self.pending.pop(k, None)
                self.power.demand.discard(k)
                self.scheduler.turns.pop(k, None)
                self.watcher.previous.pop(k, None)
                self.calibrator.misses.pop(k, None)
                if self.scheduler.current == k:
                    self.scheduler.current = None
                    self.scheduler.remaining = 0
                if self.scheduler.last == k:
                    self.scheduler.last = None
            for rk in [key for key in self.runners if key[0] in removed]:
                self.runners.pop(rk, None)
            self.arb.queue = [item for item in self.arb.queue if item[2].slot_id not in removed]
            heapq.heapify(self.arb.queue)
        self._invalidate_surveys()
        self.geometry = geometry
        saved = await self.store.slots(self.rack)
        for k in self.geometry:
            if k not in self.slots:
                s = saved.get(k, SlotSnapshot(slot_id=k))
                self.slots[k] = SlotStateMachine(s, self.cfg.scheduler.max_calibration_failures)
        if status["state"] == "alarm":
            self.alarm(Alarm("RACK_ALARMED", trace, str(status["last_alarm"])))
        elif self.breaker.state == CircuitState.CLOSED:
            self.gw.rearm()
            self.arb.freeze(False)
        self.power_checked = self.gw.power_supported is False
        self.connected = True
        self.telemetry.set()
        await self.store.log(self.rack, None, trace, "connected", slots=list(self.geometry))

    async def _update_power(self, readings: dict[str, PowerReading], trace: str) -> None:
        self.last_power_ms = now_ms()
        previous = {k: f.data.hot for k, f in self.slots.items()}
        self.power.ingest(readings)
        for k in readings.keys() & self.slots.keys():
            s = self.slots[k].data
            if s.hot != previous[k]:
                await self.store.log(
                    self.rack,
                    k,
                    trace,
                    "thermal.throttle" if s.hot else "thermal.recovered",
                    temp_c=s.temp_c,
                )
            await self.store.save_slot(self.rack, s)
        await self.store.log(
            self.rack,
            None,
            trace,
            "power.telemetry",
            slots={k: r.model_dump() for k, r in readings.items()},
        )
        self.power_checked = True

    async def _event(self, event: Event) -> None:
        if event.type == "hardware.alarm":
            self.alarm(Alarm(event.type, event.trace_id, str(event.payload)))
        if event.type == "power.telemetry":
            readings = {
                k: PowerReading.model_validate(v) for k, v in event.payload["slots"].items()
            }
            self.last_ws_power = time.monotonic()
            await self._update_power(readings, event.trace_id)
            self.telemetry.set()
        else:
            await self.store.log(
                self.rack,
                None,
                event.trace_id,
                event.type,
                ts_ms=event.ts_ms,
                event_id=event.event_id,
                body=event.payload,
            )

    async def _listen(self) -> None:
        delay = self.cfg.circuit_breaker.reconnect_ms
        while True:
            stream = self.gw.stream(delay)
            try:
                async for message in stream:
                    if message == "connected":
                        await self._connect()
                    elif message == "disconnected":
                        break
                    else:
                        await self._event(message)
            except Exception as exc:
                logger.warning("subscription interrupted: %s", exc)
            finally:
                self.connected = False
                self.arb.freeze()
                self.gw.trip(Alarm("WS_LOST", trace_id(), "subscription unavailable"))
                await stream.aclose()
            await self.store.log(self.rack, None, trace_id(), "disconnected")
            await asyncio.sleep(delay / 1000)

    async def _energy(self) -> None:
        warned = False
        while True:
            try:
                await asyncio.wait_for(self.telemetry.wait(), timeout=self.cfg.power_thermal.poll_s)
            except TimeoutError:
                pass
            self.telemetry.clear()
            if not self.connected or self.gw.stopped.is_set() or self.gw.power_supported is False:
                continue
            trace = trace_id()
            try:
                stale = time.monotonic() - self.last_ws_power >= self.cfg.power_thermal.poll_s
                if not stale:
                    warned = False
                if not self.power_checked or stale:
                    if self.power_checked and not warned:
                        logger.warning("power.telemetry missing, polling REST [%s]", trace)
                        await self.store.log(self.rack, None, trace, "power.poll_fallback")
                        warned = True
                    previous = self.last_ws_power
                    async with asyncio.timeout(self.cfg.power_thermal.poll_s):
                        data = await self.gw.power(trace)
                    if data is None:
                        await self.store.log(self.rack, None, trace, "power.unavailable")
                        if not self.gw.power_supported and self.gw.power_supported is not None:
                            self.power_checked = True
                        continue
                    if previous == self.last_ws_power:
                        await self._update_power(data, trace)
                await self.power.reconcile()
            except Alarm as exc:
                self.alarm(exc)
            except Exception as exc:
                logger.warning("power unavailable: %s", exc)
                await self.store.log(self.rack, None, trace, "power.error", reason=str(exc))

    def _changes(self, changes: dict[str, float]) -> None:
        for key in changes:
            if (
                self.current
                and key != self.current.slot_id
                and not any(w.slot_id == key for _, _, w in self.arb.queue)
            ):
                work = Work(key, Priority.HIGH, source="sentry")
                if self._allowed(work):
                    self.arb.submit(work)

    def _runner(self, work: Work) -> SeeDecideActRunner:
        k = work.slot_id
        policy = work.policy or self.cfg.scheduler.policies.get(k, self.cfg.policy)
        if (k, policy) not in self.runners:
            cfg = self.cfg.model_copy(
                update=dict(
                    slot_id=k,
                    policy=policy,
                    max_age_ms=min(self.cfg.max_age_ms, self.cfg.scheduler.max_intent_age_ms),
                )
            )
            r = SeeDecideActRunner(
                cfg, self.gw, CameraClient(cfg, self.http), calibrator=self.calibrator
            )
            r.on_change = self._changes
            self.runners[k, policy] = r
        return self.runners[k, policy]

    def _schedule(self) -> None:
        now = now_ms()
        for k, f in self.slots.items():
            if (
                f.data.drift
                and not f.blocked
                and f.data.cooldown_until_ms <= now
                and not any(w.slot_id == k for _, _, w in self.arb.queue)
            ):
                prev = self.pending.get(k)
                self.arb.submit(
                    Work(k, Priority.HIGH, "recover", prev.policy if prev else None, "drift")
                )
        if not self.arb.queue:
            normal = self.scheduler.next(now)
            if normal:
                self.arb.submit(normal)

    def _delay(self, key: str) -> float:
        last = self.scheduler.last
        if not last or last not in self.geometry or key not in self.geometry:
            return 0

        def center(k: str) -> tuple[float, float]:
            a, _, b, _ = self.geometry[k].calibration_points.physical_mm
            return ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)

        return self.scheduler.switch_ms(key, math.dist(center(last), center(key)))

    def _pacing(self, work: Work) -> tuple[float, float]:
        last = self.scheduler.last
        if last is None or last != work.slot_id:
            return self._delay(work.slot_id), 0.0
        if work.priority == Priority.NORMAL and work.kind == "run_once":
            return 0.0, self.scheduler.intra_burst_ms(work.slot_id)
        return 0.0, 0.0

    async def _execute(self, w: Work, expired: bool, delay: float, think_ms: float = 0.0) -> None:
        k = w.slot_id
        f = self.slots[k]
        trace = w.trace
        f.data.last_trace_id = trace
        cal = w.kind in ("recover", "recalibrate")
        preempt = w.priority == Priority.HIGH and self.scheduler.current is not None
        parent = self.pending.get(k)
        await self.store.log(
            self.rack,
            k,
            trace,
            "dispatch",
            priority=w.priority.name,
            source=w.source,
            kind=w.kind,
            expired=expired,
            wait_ms=round(1000 * (time.monotonic() - w.queued_at), 2),
            switch_ms=delay,
            think_ms=round(think_ms, 2),
            preempt=preempt,
            active=self.scheduler.active,
            parent_trace_id=parent.trace if parent else None,
        )
        ok = False
        outcome = "failed"
        reason = ""
        try:
            runner = self._runner(w)
            same_slot = (
                self._last_healthy_slot == k
                and not cal
                and not f.data.drift
                and not f.data.faulted
            )
            if not same_slot:
                runner.invalidate_survey()
                if self.calibrator.active_slot_id == k:
                    self.calibrator.active_slot_id = None
            self._last_healthy_slot = None
            ok = await runner.run_managed(trace, cal)
            f.finish(ok, now_ms(), calibration=cal)
            if ok:
                outcome = "completed"
                if cal:
                    self.geometry[k] = runner.slots[k]
                    if w.kind == "recover":
                        retry = Work(k, Priority.HIGH, policy=w.policy, source="retry")
                        await self.store.log(
                            self.rack, k, trace, "retry.queued", retry_trace_id=retry.trace
                        )
                        self.arb.submit(retry)
                    self.pending.pop(k, None)
                else:
                    self._last_healthy_slot = k
        except OrientationAnomaly as exc:
            reason = str(exc)
            affected = self.slots[exc.slot_id]
            affected.data.faulted = True
            affected.refresh(now_ms())
            self.pending.pop(exc.slot_id, None)
        except DriftDetected:
            f.mark_drift(now_ms())
            if w.source == "retry":
                f.data.faulted = True
                f.refresh(now_ms())
                outcome = "failed"
                reason = "纠偏后再次漂移，等待人工标定"
            else:
                self.pending[k] = w
                outcome = "drift"
        except Alarm as exc:
            self.alarm(exc)
            reason = str(exc)
        except Exception as exc:
            reason = str(exc)
            if self._allowed(w):
                f.finish(False, now_ms(), calibration=cal)
        finally:
            self.watcher.previous.pop(k, None)
            if w.priority == Priority.NORMAL:
                self.scheduler.finish(k, now_ms(), ok)
            if outcome == "drift":
                f.data.cooldown_until_ms = 0
            if cal and not ok:
                f.cooldown(now_ms() + self.cfg.scheduler.cooldown_ms, now_ms())
            path = self.cfg.artifacts / trace / "events.jsonl"
            if path.is_file():
                for line in path.read_text(encoding="utf-8").splitlines():
                    row = json.loads(line)
                    row.pop("trace_id")
                    await self.store.log(self.rack, k, trace, row.pop("event"), **row)
            for slot in self.slots.values():
                await self.store.save_slot(self.rack, slot.data)
            await self.store.log(self.rack, k, trace, outcome, reason=reason, state=f.data.state)

    async def _worker(self) -> None:
        while True:
            if self.ready:
                self._schedule()
            if not self.ready or not self.arb.ready:
                await asyncio.sleep(0.03)
                continue
            # A higher priority arrival can interrupt an empty travel or reading delay.
            next_work = self.arb.queue[0][2]
            delay, think_ms = self._pacing(next_work)
            wait_ms = delay + think_ms
            if wait_ms:
                self.arb.changed.clear()
                try:
                    await asyncio.wait_for(self.arb.changed.wait(), timeout=wait_ms / 1000)
                    continue
                except TimeoutError:
                    if not self.ready or self.arb.queue[0][2] != next_work:
                        continue
            async with self.arb.window() as work:
                if not self._allowed(work):
                    await self.store.log(self.rack, work.slot_id, work.trace, "skipped")
                    continue
                self.current = work
                try:

                    async def grant(
                        expired: bool, d: float = delay, th: float = think_ms
                    ) -> None:
                        await self._execute(work, expired, d, th)

                    await self.scheduler.dispatch(
                        work,
                        time.monotonic(),
                        grant,
                    )
                finally:
                    self.current = None
