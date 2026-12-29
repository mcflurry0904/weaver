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
from ..macros.engine import MacroEngine
from ..macros.models import MacroStep
from ..macros.review import EngagePolicy, PendingReview, Review
from ..models import PowerReading, Slot, SlotSnapshot
from ..ops.circuit_breaker import AlarmCircuitBreaker, CircuitState
from ..ops.power_thermal import PowerThermalGuard
from ..scheduler.anti_mutex import AntiMutexScheduler
from ..scheduler.arbiter import Priority, RackArbiter, Work, trace_id
from ..scheduler.fsm import SlotStateMachine
from ..storage.store import StateStore
from ..vision.calibrator import DriftCalibrator, OrientationAnomaly
from .events import EventHub

logger = logging.getLogger(__name__)


class MultiSlotOrchestrator:
    def __init__(self, cfg: WeaverConfig):
        self.cfg = cfg
        self.rack = cfg.rack_id
        self.store = StateStore(cfg.storage.path)
        self.macros = MacroEngine(self.rack, self.store)
        self.hub = EventHub(self.rack)
        self.macros.emit = self.hub.emit
        self.owner: str | None = None
        self.handoff_lock = asyncio.Lock()
        self.stopping = 0
        self.draining = False
        self.gantry: dict[str, Any] = {}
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
        await self.macros.restore()
        self.owner = await self.store.handoff(self.rack)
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
            and self.owner is None
            and not self.breaker.paused
            and not self.gw.stopped.is_set()
        )

    def status(self) -> dict[str, Any]:
        return dict(
            rack_id=self.rack,
            gateway_url=self.cfg.gateway_url,
            gantry=self.gantry,
            eval_owner=self.owner,
            draining=self.draining,
            stopping=bool(self.stopping),
            connected=self.connected,
            paused=self.breaker.paused,
            breaker=self.breaker.state,
            active=self.scheduler.active,
            slot_policies={
                k: self.cfg.scheduler.policies.get(k, self.cfg.policy) for k in self.slots
            },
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

    def queue(self, slot: str | None = None) -> list[dict[str, Any]]:
        rows = [
            run.summary() for run in self.macros.queue.values() if not slot or run.slot_id == slot
        ]
        works = ([self.current] if self.current else []) + [w for _, _, w in sorted(self.arb.queue)]
        for w in works:
            if not w.run_id and (not slot or slot == w.slot_id):
                rows.append(
                    dict(
                        run_id=w.trace,
                        slot_id=w.slot_id,
                        rack_id=self.rack,
                        status="RUNNING" if w == self.current else "QUEUED",
                        label="底层手控" if w.source == "api" else "调度巡航",
                        source="manual_debug" if w.source == "api" else "scheduler_auto",
                        completed=0,
                        total=1,
                    )
                )
        return rows

    def snapshot(self, slot: str | None = None) -> dict[str, Any]:
        return dict(
            rack=self.status(),
            slots=[v.data.model_dump() for k, v in self.slots.items() if not slot or slot == k],
            macros=self.queue(slot),
        )

    def broadcast(self) -> None:
        self.hub.emit(
            "rack.updated",
            None,
            self.status() | {"jobs": [r for r in self.queue() if r["source"] != "macro_manual"]},
        )

    def slot_event(self, key: str, kind: str = "slot.updated") -> None:
        self.hub.emit(kind, key, self.slots[key].data.model_dump())

    async def handoff(self, owner: str | None) -> None:
        async with self.handoff_lock:
            if owner:
                self.owner = owner
                self.draining = True
                self.arb.changed.set()
                self.broadcast()
                async with self.breaker.lock, self.arb.lock, self.power.lock:
                    self._invalidate_surveys()
            await self.store.set_handoff(self.rack, owner)
            self.owner = owner
            self.draining = False
            self.telemetry.set()
            await self.store.log(self.rack, None, trace_id(), "eval.handoff", owner=owner)
            self.hub.emit("eval.handoff", None, dict(owner=owner, enabled=bool(owner)))
            self.broadcast()

    async def estop(self, reason: str) -> dict[str, Any]:
        trace = trace_id()
        self.stopping += 1
        self.breaker.freeze(Alarm("E_STOP", trace, reason))
        self.breaker.state = CircuitState.CIRCUIT_OPEN
        self._invalidate_surveys()
        self.hub.emit("alarm.triggered", None, dict(trace_id=trace, reason=reason))
        self.broadcast()

        # 先发急停，不等待窗口、数据库或复位锁。
        async def send() -> dict[str, Any]:
            async with asyncio.timeout(5):
                result = await self.gw.estop(trace, reason)
                if result.get("state") != "alarm" or result.get("z_is_down") is not False:
                    raise ValueError("网关未确认急停及抬笔")
                return result

        request = asyncio.create_task(send())
        try:
            await self.breaker.persist()
            await self.store.log(self.rack, None, trace, "estop", reason=reason)
            result = await request
            self.gw.local_stops.append(trace)
            self.update_gantry(result)
            return self.status() | dict(trace_id=trace, stopping=False)
        except Exception as exc:
            await self.store.log(self.rack, None, trace, "estop.failed", reason=str(exc))
            raise
        finally:
            self.stopping -= 1
            self.broadcast()

    def update_gantry(self, data: dict[str, Any]) -> None:
        xy = data.get("final_gantry_mm", data.get("gantry_mm"))
        if xy:
            self.gantry = dict(x=xy[0], y=xy[1], z_is_down=data["z_is_down"])
            self.hub.emit("gantry.updated", None, self.gantry)

    def _allowed(self, work: Work) -> bool:
        fsm = self.slots.get(work.slot_id)
        if fsm is None:
            return False
        s = fsm.data
        if work.run_id:
            run = self.macros.queue.get(work.run_id)
            if not run or run.slot_id != s.slot_id:
                return False
            if work != self.current:
                selected = self.macros.next(self.slots, now_ms())
                if not selected or selected.run_id != work.run_id:
                    return False
        elif work != self.current and (
            s.slot_id in self.macros.reserved()
            or (work.source != "api" and s.target_kind != "web_mock")
        ):
            return False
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
        self.hub.emit("alarm.triggered", None, dict(trace_id=exc.trace_id, reason=str(exc)))
        self.broadcast()
        self.reset_needed.set()

    async def _recovery(self) -> None:
        while True:
            await self.reset_needed.wait()
            self.reset_needed.clear()
            if self.owner:
                self.breaker.state = CircuitState.CIRCUIT_OPEN
                await self.breaker.persist()
            else:
                await self.breaker.recover()
            self.broadcast()
            if not self.connected:
                self.arb.freeze()
            self.telemetry.set()

    async def _connect(self) -> None:
        trace = trace_id()
        status = await self.gw.status(trace)
        self.update_gantry(status)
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
                if "cartridge_id" not in s.model_fields_set:
                    s.cartridge_id = self.cfg.scheduler.policies.get(k, self.cfg.policy)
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
        self.broadcast()
        for key in self.slots:
            self.slot_event(key)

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
            self.slot_event(k, "slot.telemetry")
        await self.store.log(
            self.rack,
            None,
            trace,
            "power.telemetry",
            slots={k: r.model_dump() for k, r in readings.items()},
        )
        self.power_checked = True
        self.broadcast()

    async def _event(self, event: Event) -> None:
        if event.type == "action.completed":
            self.update_gantry(event.payload)
        if event.type == "slot.updated" and event.payload.get("slot_id") in self.slots:
            self.slot_event(event.payload["slot_id"])
        if self.gw.stop_echo(event):
            await self.store.log(
                self.rack,
                None,
                event.trace_id,
                "estop.ack",
                event_id=event.event_id,
                ts_ms=event.ts_ms,
                body=event.payload,
            )
            return
        if event.type == "hardware.alarm" and event.payload.get("source") == "manual":
            self.breaker.freeze(Alarm(event.type, event.trace_id, str(event.payload)))
            self.breaker.state = CircuitState.CIRCUIT_OPEN
            self._invalidate_surveys()
            if (
                not self.gw.alarm
                or self.gw.alarm.code != "E_STOP"
                or self.gw.alarm.trace_id != event.trace_id
            ):
                self.hub.emit("alarm.triggered", None, event.payload)
            self.broadcast()
            await self.breaker.persist()
        elif event.type == "hardware.alarm":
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
            self.broadcast()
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
                if not self.owner:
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
        if self.slots[k].data.cartridge_id in ("feed_scroll", "target_grid") and not work.policy:
            policy = (
                "feed_scroll" if self.slots[k].data.cartridge_id == "feed_scroll" else "target_grid"
            )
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
        excluded = self.macros.reserved() | {
            k for k, f in self.slots.items() if f.data.target_kind != "web_mock"
        }
        for k, f in self.slots.items():
            if (
                k not in excluded
                and f.data.drift
                and not f.blocked
                and f.data.cooldown_until_ms <= now
                and not any(w.slot_id == k for _, _, w in self.arb.queue)
            ):
                prev = self.pending.get(k)
                self.arb.submit(
                    Work(k, Priority.HIGH, "recover", prev.policy if prev else None, "drift")
                )
        if not self.arb.queue:
            normal = self.macros.next(self.slots, now)
            if normal:
                self.scheduler.prefer(normal.slot_id, now)
            else:
                normal = self.scheduler.next(now, excluded)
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
        run = self.macros.get(w.run_id) if w.run_id else None
        review = Review(run) if run else None
        started = now_ms()
        pending_review = False
        if run:
            run.current.trace_id = trace
            run.transition("RUNNING")
            await self.macros.save(run)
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
            macro_run_id=w.run_id,
            step_id=run.current.step_id if run else None,
            label=run.current.description if run else None,
            kind=w.kind,
            phase=run.current.phase if run else None,
            mock=bool(run and run.current.mock),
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
                self._last_healthy_slot == k and not cal and not f.data.drift and not f.data.faulted
            )
            if not same_slot:
                runner.invalidate_survey()
                if self.calibrator.active_slot_id == k:
                    self.calibrator.active_slot_id = None
            self._last_healthy_slot = None
            if review and review.step.mock:
                ok = review.simulate()
                await self.store.log(
                    self.rack, k, trace, "verified", hit=ok, signal="mock_" + review.step.phase
                )
            else:
                original = runner.policy
                runner.review = review
                if review and review.step.phase == "engage":
                    runner.policy = EngagePolicy()
                try:
                    ok = await runner.run_managed(trace, cal)
                finally:
                    runner.policy = original
                    runner.review = None
                f.finish(ok, now_ms(), calibration=cal)
            if not ok:
                reason = "视觉验收未通过"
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
        except PendingReview as exc:
            pending_review = bool(run and run.execution_mode != "autonomous")
            reason = str(exc)
        except OrientationAnomaly as exc:
            reason = str(exc)
            affected = self.slots[exc.slot_id]
            affected.data.faulted = True
            affected.refresh(now_ms())
            self.pending.pop(exc.slot_id, None)
        except DriftDetected:
            f.mark_drift(now_ms())
            if run:
                if run.completed and run.steps[run.completed - 1].phase == "recalibrate":
                    reason = "纠偏后再次漂移，请人工检查"
                    f.data.faulted = True
                else:
                    run.transition("QUEUED")
                    run.steps.insert(
                        run.completed,
                        MacroStep(phase="recalibrate", description="漂移纠偏", risk=True),
                    )
                    outcome = "drift"
            elif w.source == "retry":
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
            if (
                run
                and not ok
                and not pending_review
                and outcome != "drift"
                and (run.execution_mode != "autonomous" and not f.data.faulted and self.ready)
            ):
                run.current.intent = None
                pending_review = True
            if pending_review:
                outcome = "awaiting_approval"
            if w.priority == Priority.NORMAL and not pending_review:
                self.scheduler.finish(k, now_ms(), ok)
            if outcome == "drift":
                f.data.cooldown_until_ms = 0
            if cal and not ok and not pending_review:
                f.cooldown(now_ms() + self.cfg.scheduler.cooldown_ms, now_ms())
            path = self.cfg.artifacts / trace / "events.jsonl"
            if path.is_file():
                for line in path.read_text(encoding="utf-8").splitlines():
                    row = json.loads(line)
                    row.pop("trace_id")
                    await self.store.log(self.rack, k, trace, row.pop("event"), **row)
            if run and review and review.step.intent:
                await self.store.log(self.rack, k, trace, "proposal", intent=review.step.intent)
            if run and outcome != "drift":
                await self.macros.finish(run, ok, reason, pending_review, now_ms() - started)
            elif run:
                await self.macros.save(run)
            for slot in self.slots.values():
                await self.store.save_slot(self.rack, slot.data)
            await self.store.log(self.rack, k, trace, outcome, reason=reason, state=f.data.state)
            self.hub.emit(
                "trace.step", k, dict(trace_id=trace, status=outcome, macro_run_id=w.run_id)
            )
            self.slot_event(k)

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
                    if not self.ready or not self.arb.queue or self.arb.queue[0][2] != next_work:
                        continue
            async with self.arb.window() as work:
                if not self._allowed(work):
                    await self.store.log(self.rack, work.slot_id, work.trace, "skipped")
                    continue
                self.current = work
                self.broadcast()
                try:

                    async def grant(expired: bool, d: float = delay, th: float = think_ms) -> None:
                        await self._execute(work, expired, d, th)

                    await self.scheduler.dispatch(
                        work,
                        time.monotonic(),
                        grant,
                    )
                finally:
                    self.current = None
                    self.broadcast()
