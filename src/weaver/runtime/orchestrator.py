import asyncio
import heapq
import logging
import math
import time
from contextlib import suppress
from typing import Any

import httpx

from ..brain import BrainExecutor, CommandParser, RackObserver, ShadowBrain, TuningController
from ..clients.camera import CameraClient, now_ms
from ..clients.gateway import Alarm, Event, GatewayClient, GatewayError
from ..clients.llm import LLMRouter
from ..cloths.registry import ProviderRegistry
from ..config import WeaverConfig
from ..loop.runner import DriftDetected, SeeDecideActRunner
from ..macros.engine import MacroEngine
from ..macros.models import MacroRun, MacroStep
from ..macros.review import EngagePolicy, PendingReview, Review
from ..models import PowerControlMode, PowerReading, RunMode, Slot, SlotSnapshot, SlotState
from ..ops.circuit_breaker import AlarmCircuitBreaker, CircuitState
from ..ops.power_thermal import PowerThermalGuard
from ..policies.magic_cloth import (
    CardSwipePolicy,
    DrawCanvasPolicy,
    VisionGuidedPolicy,
    WhackPolicy,
)
from ..scheduler.anti_mutex import AntiMutexScheduler
from ..scheduler.arbiter import Priority, RackArbiter, Work, WorkWithdrawn, trace_id
from ..scheduler.fsm import SlotStateMachine
from ..storage.store import StateStore
from ..vision.calibrator import DriftCalibrator, OrientationAnomaly
from .events import EventHub
from .sentry import SentryMonitor
from .video import VideoHub

logger = logging.getLogger(__name__)


def _macro_history(run: MacroRun | None) -> tuple[str, ...]:
    if run is None or run.completed <= 0:
        return ()
    items: list[str] = []
    for idx, step in enumerate(run.steps[: run.completed], 1):
        intent = step.intent if isinstance(step.intent, dict) else {}
        t = intent.get("type")
        if t == "tap" and isinstance(intent.get("pixel_xy"), list | tuple):
            px = intent["pixel_xy"]
            items.append(f"step{idx}:tap({int(px[0])},{int(px[1])})")
        elif t == "swipe":
            items.append(f"step{idx}:swipe")
        else:
            items.append(f"step{idx}:{step.phase}")
    return tuple(items[-4:])


class PowerControlError(RuntimeError):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


class MultiSlotOrchestrator:
    def __init__(self, cfg: WeaverConfig):
        self.cfg = cfg
        self.rack = cfg.rack_id
        self.run_mode: RunMode = "cruise" if cfg.scheduler.autostart else "standby"
        self.auto_cruise_enabled = cfg.scheduler.autostart
        self.store = StateStore(cfg.storage.path)
        self.hub = EventHub(self.rack)
        self.cloths = ProviderRegistry(self.hub.emit)
        self.macros = MacroEngine(self.rack, self.store, cloths=self.cloths)
        self.macros.emit = self.hub.emit
        self.switching: set[str] = set()
        self.stopping = 0
        self.gantry: dict[str, Any] = {}
        self.http = httpx.AsyncClient(timeout=30, trust_env=False)
        self.gw = GatewayClient(cfg, self.http)
        self.llm = LLMRouter(cfg.llm, self.http, self.store, self.rack)
        self.gw.before_motion = self._permit
        self.arb = RackArbiter(self.rack)
        self.arb.freeze()
        self.breaker = AlarmCircuitBreaker(cfg.circuit_breaker, self.gw, self.arb, self.store)
        self.slots: dict[str, SlotStateMachine] = {}
        self.geometry: dict[str, Slot] = {}
        self.scheduler = AntiMutexScheduler(cfg.scheduler, self.slots)
        self.power = PowerThermalGuard(cfg.power_thermal, self.slots, self.gw, self.store)
        self.power.on_change = self._on_power_changed
        self.calibrator = DriftCalibrator(cfg)
        self.watcher = self.calibrator.watcher
        self.sentry = SentryMonitor(self)
        self.video = VideoHub(self)
        self.observer = RackObserver(self)
        self.parser = CommandParser(self.observer, self.llm)
        self.executor = BrainExecutor(self)
        self.tuner = TuningController(self)
        self.brain = ShadowBrain(
            self.observer,
            self.llm,
            self.store,
            self.hub.emit,
            cfg.brain,
            self.rack,
            executor=self.executor,
            tuner=self.tuner,
            mode_getter=lambda: self.run_mode,
        )
        self.hub.hooks.append(self.brain.on_event)
        self.runners: dict[tuple[str, str], SeeDecideActRunner] = {}
        self.connected = False
        self.current: Work | None = None
        self.tasks: list[asyncio.Task[None]] = []
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self.reset_needed = asyncio.Event()
        self.telemetry = asyncio.Event()
        self.pending: dict[str, Work] = {}
        self.last_power_ms: int | None = None
        self.last_ws_power = 0.0
        self.power_checked = False
        self.fatal = False
        self._last_healthy_slot: str | None = None

    def invalidate_surveys(self) -> None:
        self._last_healthy_slot = None
        self.calibrator.active_slot_id = None
        for runner in self.runners.values():
            runner.invalidate_survey()

    async def start(self) -> None:
        await self.store.open()
        await self.breaker.restore()
        await self.macros.restore(hold_queued=not self.auto_cruise_enabled)
        await self.brain.restore()
        await self.tuner.restore()
        self.tasks = [
            asyncio.create_task(fn())
            for fn in (
                self._listen,
                self._energy,
                self._recovery,
                self._worker,
                self.sentry.poll,
                self.brain.run,
            )
        ]
        self.tasks.append(asyncio.create_task(self.cloths.monitor()))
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
        self.hub.close()
        await self.brain.close()
        await self.video.close()
        for t in (*self.tasks, *self._bg_tasks):
            t.cancel()
        await asyncio.gather(*self.tasks, *self._bg_tasks, return_exceptions=True)
        await self.http.aclose()
        await self.store.close()

    def schedule_reconcile_provider(self, provider_id: str) -> None:
        if not any(
            fsm.data.target_kind == "magic_cloth"
            and fsm.data.cloth_provider_id == provider_id
            and fsm.data.cartridge_id
            for fsm in self.slots.values()
        ):
            return
        task = asyncio.create_task(self.reconcile_provider(provider_id))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def reconcile_provider(self, provider_id: str) -> None:
        from ..cloths import proxy
        from ..cloths.models import MountChoice

        provider = self.cloths.get(provider_id)
        if not provider:
            return
        reconciled = False
        for key, fsm in list(self.slots.items()):
            slot = fsm.data
            if (
                slot.target_kind != "magic_cloth"
                or slot.cloth_provider_id != provider_id
                or not slot.cartridge_id
                or self.busy(key)
            ):
                continue
            self.switching.add(key)
            try:
                choice = MountChoice(
                    provider_id=provider_id,
                    cloth_id=slot.cartridge_id,
                    route=slot.cloth_route,
                    seed=slot.cloth_seed or 0,
                    params=slot.cloth_params,
                )
                receipt = await proxy.mount(provider, key, choice)
                current_slot = fsm.data
                if (
                    current_slot.target_kind == "magic_cloth"
                    and current_slot.cloth_provider_id == provider_id
                ):
                    if current_slot.cloth_backend != receipt.backend:
                        current_slot.cloth_backend = receipt.backend
                        await self.store.save_slot(self.rack, current_slot)
                        self.slot_event(key)
                    reconciled = True
            except (httpx.HTTPError, proxy.Rejected, ValueError) as exc:
                logger.warning("reconcile %s on %s failed: %s", provider_id, key, exc)
            finally:
                self.switching.discard(key)
                self.arb.changed.set()
        if reconciled:
            self.invalidate_surveys()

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

    @property
    def standby(self) -> bool:
        return (
            self.ready
            and self.run_mode == "standby"
            and not self.auto_cruise_enabled
            and self.current is None
            and not self.arb.queue
            and not self.macros.queue
        )

    def set_run_mode(self, mode: RunMode) -> None:
        if mode == "autopilot":
            if not self.ready:
                raise RuntimeError("机柜暂停或未就绪，无法进入托管模式")
            if not self.llm.describe().get("configured"):
                raise RuntimeError("未配置可用 LLM，无法进入托管模式")
            self.run_mode = "autopilot"
            self.set_auto_cruise(False, keep_mode=True)
            self.brain.clear_human_yields()
            self.brain.on_event("mode.autopilot", None, {})
            self.hub.emit("brain.updated", None, self.brain.summary())
            return
        self.run_mode = mode
        self.set_auto_cruise(mode == "cruise", keep_mode=True)
        self.hub.emit("brain.updated", None, self.brain.summary())

    def set_auto_cruise(self, enabled: bool, *, keep_mode: bool = False) -> None:
        # 只在本次服务进程内生效。撤回排队的自动工作，已获准的原子窗口正常收尾。
        self.auto_cruise_enabled = enabled
        if not keep_mode:
            self.run_mode = "cruise" if enabled else "standby"
        if not enabled:
            self.arb.discard_automatic()
            self.pending.clear()
            self.scheduler.current = None
            self.scheduler.remaining = 0
            for key, fsm in self.slots.items():
                if fsm.active:
                    fsm.active = False
                    fsm.refresh(now_ms())
                    self.slot_event(key)
            if self.current is None:
                self.invalidate_surveys()
        self.telemetry.set()
        self.arb.changed.set()
        self.broadcast()

    def status(self) -> dict[str, Any]:
        return dict(
            rack_id=self.rack,
            gateway_url=self.cfg.gateway_url,
            gantry=self.gantry,
            stopping=bool(self.stopping),
            connected=self.connected,
            paused=self.breaker.paused,
            auto_cruise_enabled=self.auto_cruise_enabled,
            run_mode=self.run_mode,
            standby=self.standby,
            breaker=self.breaker.state,
            active=self.scheduler.active,
            slot_policies={
                k: self.cfg.scheduler.policies.get(k, self.cfg.policy) for k in self.slots
            },
            charging_limit=self.cfg.power_thermal.max_concurrent_charging,
            max_concurrent_charging=self.cfg.power_thermal.max_concurrent_charging,
            charging_count=self.charging_count(),
            temp_high_c=self.cfg.power_thermal.temp_high_c,
            manual_charge_cutoff_pct=self.cfg.power_thermal.manual_charge_cutoff_pct,
            ready=self.ready,
            running_slot=self.current.slot_id if self.current and self.current.slot_id else None,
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
            if w.kind != "sweep" and not w.run_id and (not slot or slot == w.slot_id):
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

    def charging_count(self) -> int:
        return sum(1 for fsm in self.slots.values() if fsm.data.charging)

    def slot_payload(self, key: str) -> dict[str, Any]:
        return self.slots[key].data.model_dump(mode="json") | {
            "max_concurrent_charging": self.cfg.power_thermal.max_concurrent_charging,
            "charging_count": self.charging_count(),
        }

    def _on_power_changed(self, key: str) -> None:
        if key in self.slots:
            self.slot_event(key)
        self.broadcast()

    def snapshot(self, slot: str | None = None) -> dict[str, Any]:
        return dict(
            rack=self.status(),
            slots=[self.slot_payload(k) for k in self.slots if not slot or slot == k],
            macros=self.queue(slot),
            sentry=self.sentry.state(),
            mission=self.brain.active_mission.model_dump(mode="json")
            if self.brain.active_mission
            else None,
            brain=self.brain.summary(),
            proposals=self.brain.list_pending_proposals(),
            tuning=self.tuner.status(),
        )

    def broadcast(self) -> None:
        self.hub.emit(
            "rack.updated",
            None,
            self.status() | {"jobs": [r for r in self.queue() if r["source"] != "macro_manual"]},
        )

    def slot_event(self, key: str, kind: str = "slot.updated") -> None:
        self.hub.emit(kind, key, self.slot_payload(key))

    async def estop(self, reason: str) -> dict[str, Any]:
        trace = trace_id()
        self.stopping += 1
        self.run_mode = "standby"
        self.auto_cruise_enabled = False
        self.breaker.freeze(Alarm("E_STOP", trace, reason))
        self.breaker.state = CircuitState.CIRCUIT_OPEN
        self.invalidate_surveys()
        self.hub.emit("alarm.triggered", None, dict(trace_id=trace, reason=reason))
        self.hub.emit("brain.updated", None, self.brain.summary())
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

    def busy(self, key: str) -> bool:
        return (
            key in self.switching
            or key in self.macros.reserved()
            or (
                self.current is not None
                and (self.current.kind == "sweep" or self.current.slot_id == key)
            )
            or any(w.slot_id == key and w.source == "api" for _, _, w in self.arb.queue)
        )

    def _allowed(self, work: Work) -> bool:
        if work.kind == "sweep":
            return self.ready
        if work.automatic and not self.auto_cruise_enabled and work != self.current:
            return False
        fsm = self.slots.get(work.slot_id)
        if fsm is None or work.slot_id in self.switching:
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
            s.slot_id in self.macros.reserved() or (work.source != "api" and not s.patrol_enabled)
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
        if self.run_mode != "cruise":
            self.run_mode = "standby"
            self.set_auto_cruise(False, keep_mode=True)
        self.invalidate_surveys()
        self.breaker.freeze(exc)
        self.hub.emit("alarm.triggered", None, dict(trace_id=exc.trace_id, reason=str(exc)))
        self.hub.emit("brain.updated", None, self.brain.summary())
        self.broadcast()
        self.reset_needed.set()

    async def _recovery(self) -> None:
        while True:
            await self.reset_needed.wait()
            self.reset_needed.clear()
            recovered = await self.breaker.recover(
                can_recover=lambda: self.auto_cruise_enabled
            )
            if not recovered and self.breaker.state == CircuitState.CIRCUIT_OPEN:
                self.set_auto_cruise(False, keep_mode=False)
                self.hub.emit("brain.updated", None, self.brain.summary())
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
                self.power._revoked_stops.discard(k)
                self.scheduler.turns.pop(k, None)
                self.watcher.previous.pop(k, None)
                self.watcher.readings.pop(k, None)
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
        self.invalidate_surveys()
        self.geometry = geometry
        saved = await self.store.slots(self.rack)
        for k in self.geometry:
            if k not in self.slots:
                s = saved.get(k, SlotSnapshot(slot_id=k))
                # 旧档案没有真实的服务回执，保持只接受显式操作，不能自动点击。
                if s.target_kind == "magic_cloth" and not s.cloth_provider_id:
                    s.target_kind = "web_mock"
                    s.control_mode = "macro"
                    s.cloth_backend = None
                    s.cartridge_id = self.cfg.scheduler.policies.get(k, self.cfg.policy)
                if "cartridge_id" not in s.model_fields_set:
                    s.cartridge_id = self.cfg.scheduler.policies.get(k, self.cfg.policy)
                self.slots[k] = SlotStateMachine(s, self.cfg.scheduler.max_calibration_failures)
                self.slots[k].refresh(now_ms())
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
        for item in self.cloths.providers():
            if item.get("online"):
                self.schedule_reconcile_provider(item["provider_id"])

    async def _update_power(self, readings: dict[str, PowerReading], trace: str) -> None:
        self.last_power_ms = now_ms()
        async with self.power.lock:
            previous = {k: f.data.hot for k, f in self.slots.items()}
            revoked = self.power.ingest(readings)
            revoked_slots = {r.slot_id for r in revoked}
            await self.power.flush_revocations(trace)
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
                if k in revoked_slots or s.hot != previous[k]:
                    self.slot_event(k, "slot.updated")
            await self.store.log(
                self.rack,
                None,
                trace,
                "power.telemetry",
                slots={k: r.model_dump() for k, r in readings.items()},
            )
            self.power_checked = True
            self.broadcast()

    async def set_slot_power_mode(
        self, slot_id: str, mode: PowerControlMode
    ) -> dict[str, Any]:
        async with self.power.lock:
            if slot_id not in self.slots:
                raise PowerControlError(404, "unknown slot")
            fsm = self.slots[slot_id]
            s = fsm.data

            if mode == PowerControlMode.FORCE_ON:
                if (
                    s.hot
                    or s.state == SlotState.THERMAL_THROTTLE
                    or (s.temp_c is not None and s.temp_c >= self.cfg.power_thermal.temp_high_c)
                ):
                    raise PowerControlError(409, "当前温度过高，禁止强制充电")
                active_other = sum(
                    1
                    for k, f in self.slots.items()
                    if k != slot_id
                    and (
                        f.data.charging
                        or (f.data.power_mode == PowerControlMode.FORCE_ON and not f.data.hot)
                    )
                )
                if not s.charging and active_other >= self.cfg.power_thermal.max_concurrent_charging:
                    raise PowerControlError(409, "已达并发充电上限，请先关闭其他槽位")

            if not self.connected:
                raise PowerControlError(503, "网关未连接，无法切换电源控制")
            if self.gw.stopped.is_set():
                raise PowerControlError(409, "机柜处于告警锁定状态，请先复位熔断")
            if self.gw.power_supported is False:
                raise PowerControlError(501, "当前机柜网关不支持可控电源硬件")

            prev_mode = s.power_mode
            prev_charging = s.charging
            prev_demand = set(self.power.demand)
            prev_revoked = set(self.power._revoked_stops)

            s.power_mode = mode
            self.power._revoked_stops.discard(slot_id)
            if mode == PowerControlMode.AUTO:
                self.power.refresh_demand(slot_id)
            else:
                self.power.demand.discard(slot_id)
            await self.store.save_slot(self.rack, s)

            desired: bool | None
            if mode == PowerControlMode.FORCE_ON:
                desired = True
            elif mode == PowerControlMode.FORCE_OFF:
                desired = False
            else:
                planned = dict(self.power.plan(auto_enabled=True))
                desired = planned.get(slot_id)
                if desired is True and self.breaker.paused:
                    desired = None

            trace = trace_id()
            if desired is not None:
                try:
                    result = await self.gw.charge(trace, slot_id, desired)
                except (
                    GatewayError,
                    httpx.HTTPError,
                    ValueError,
                    KeyError,
                    TimeoutError,
                    OSError,
                ) as exc:
                    s.power_mode = prev_mode
                    s.charging = prev_charging
                    self.power.demand = prev_demand
                    self.power._revoked_stops = prev_revoked
                    await self.store.save_slot(self.rack, s)
                    await self.store.log(
                        self.rack,
                        slot_id,
                        trace,
                        "power.mode_failed",
                        requested_mode=mode.value,
                        reason=str(exc),
                    )
                    self.slot_event(slot_id)
                    self.broadcast()
                    status_code = (
                        503
                        if isinstance(exc, (httpx.ConnectError, httpx.TimeoutException, TimeoutError))
                        else 502
                    )
                    raise PowerControlError(status_code, f"网关电源通信失败：{exc}") from exc

                if result is None:
                    s.power_mode = prev_mode
                    s.charging = prev_charging
                    self.power.demand = prev_demand
                    self.power._revoked_stops = prev_revoked
                    await self.store.save_slot(self.rack, s)
                    await self.store.log(
                        self.rack,
                        slot_id,
                        trace,
                        "power.unavailable",
                        requested_mode=mode.value,
                    )
                    self.slot_event(slot_id)
                    self.broadcast()
                    raise PowerControlError(501, "当前机柜网关不支持可控电源硬件")

                s.charging = result.charging
                if "battery_pct" in result.model_fields_set and result.battery_pct is not None:
                    s.battery_pct = result.battery_pct
                if "temp_c" in result.model_fields_set and result.temp_c is not None:
                    s.temp_c = result.temp_c
                if "fan_rpm" in result.model_fields_set:
                    s.fan_rpm = result.fan_rpm
                await self.store.save_slot(self.rack, s)

            await self.store.log(
                self.rack,
                slot_id,
                trace,
                "power.mode_changed",
                previous_mode=prev_mode.value,
                mode=mode.value,
                charging=s.charging,
            )

            if mode == PowerControlMode.AUTO and self.auto_cruise_enabled:
                try:
                    await self.power.reconcile_unlocked(
                        can_start=lambda: not self.breaker.paused,
                        auto_enabled=lambda: True,
                    )
                except Exception as exc:
                    logger.warning("power reconcile after auto mode failed: %s", exc)
                    await self.store.log(
                        self.rack, slot_id, trace, "power.error", reason=str(exc)
                    )

            self.slot_event(slot_id)
            self.broadcast()
            return self.slot_payload(slot_id)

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
            self.run_mode = "standby"
            self.invalidate_surveys()
            self.breaker.freeze(Alarm(event.type, event.trace_id, str(event.payload)))
            self.breaker.state = CircuitState.CIRCUIT_OPEN
            self.set_auto_cruise(False, keep_mode=True)
            if (
                not self.gw.alarm
                or self.gw.alarm.code != "E_STOP"
                or self.gw.alarm.trace_id != event.trace_id
            ):
                self.hub.emit("alarm.triggered", None, event.payload)
            self.hub.emit("brain.updated", None, self.brain.summary())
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
                            self.broadcast()
                        continue
                    if previous == self.last_ws_power:
                        await self._update_power(data, trace)
                await self.power.reconcile(
                    can_start=lambda: not self.breaker.paused,
                    auto_enabled=lambda: self.auto_cruise_enabled,
                )
            except Alarm as exc:
                self.alarm(exc)
            except Exception as exc:
                logger.warning("power unavailable: %s", exc)
                await self.store.log(self.rack, None, trace, "power.error", reason=str(exc))

    def _changes(self, changes: dict[str, float]) -> None:
        if not self.auto_cruise_enabled:
            return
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

    def _queue_recovery(self, now: int) -> set[str]:
        excluded = (
            self.macros.reserved()
            | self.switching
            | {k for k, f in self.slots.items() if not f.data.patrol_enabled}
        )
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
        return excluded

    def _schedule(self) -> None:
        now = now_ms()
        excluded = self._queue_recovery(now) if self.auto_cruise_enabled else None
        if self.arb.queue:
            return
        work = self.macros.next(self.slots, now)
        if work:
            self.scheduler.prefer(work.slot_id, now)
        elif self.auto_cruise_enabled:
            work = self.scheduler.next(now, excluded)
        if work:
            self.arb.submit(work)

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
            original = runner.policy
            runner.review = review
            if review:
                sp = review.step.step_params or {}
                phase = review.step.phase
                if phase == "engage":
                    runner.policy = EngagePolicy()
                elif phase == "whack":
                    runner.policy = WhackPolicy(
                        llm=self.llm,
                        step_index=int(sp.get("step_index", run.completed if run else 0)),
                        cloth_id=f.data.cartridge_id,
                        route=f.data.cloth_route or "",
                        previous_actions=_macro_history(run),
                    )
                elif phase == "swipe_card":
                    raw_dir = str(sp.get("direction") or "auto")
                    direction = (
                        raw_dir if raw_dir in ("auto", "up", "left", "right") else "auto"
                    )
                    runner.policy = CardSwipePolicy(
                        direction=direction,  # type: ignore[arg-type]
                        step_index=int(sp.get("step_index", run.completed if run else 0)),
                    )
                elif phase == "draw_canvas":
                    runner.policy = DrawCanvasPolicy(
                        step_index=int(sp.get("step_index", run.completed if run else 0)),
                    )
                elif phase == "vision_act":
                    raw_hint = str(sp.get("action_hint") or "auto")
                    hint = raw_hint if raw_hint in ("tap", "swipe", "auto") else "auto"
                    runner.policy = VisionGuidedPolicy(
                        llm=self.llm,
                        goal_text=str(sp.get("goal_text") or review.step.description),
                        cloth_id=f.data.cartridge_id,
                        route=f.data.cloth_route or "",
                        cloth_backend=f.data.cloth_backend,
                        previous_actions=_macro_history(run),
                        step_index=int(sp.get("step_index", run.completed if run else 0)),
                        action_hint=hint,  # type: ignore[arg-type]
                        params=sp,
                    )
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
                    if w.kind == "recover" and self.auto_cruise_enabled:
                        retry = Work(k, Priority.HIGH, policy=w.policy, source="retry")
                        self.arb.submit(retry)
                        await self.store.log(
                            self.rack, k, trace, "retry.queued", retry_trace_id=retry.trace
                        )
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
                if not run.active:
                    reason = "任务已取消"
                elif run.completed and run.steps[run.completed - 1].phase == "recalibrate":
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
                if self.auto_cruise_enabled:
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
                and run.active
                and not ok
                and not pending_review
                and outcome != "drift"
                and (run.execution_mode != "autonomous" and not f.data.faulted and self.ready)
            ):
                run.current.intent = None
                pending_review = True
            if pending_review:
                outcome = "awaiting_approval"
            if w.priority == Priority.NORMAL and not pending_review and self.auto_cruise_enabled:
                self.scheduler.finish(k, now_ms(), ok, refill=True)
            elif run and not self.auto_cruise_enabled:
                f.data.cooldown_until_ms = 0
                f.refresh(now_ms())
            if outcome == "drift":
                f.data.cooldown_until_ms = 0
            if cal and not ok and not pending_review:
                f.cooldown(now_ms() + self.cfg.scheduler.cooldown_ms, now_ms())
            path = self.cfg.artifacts / trace / "events.jsonl"
            if path.is_file():
                await self.store.record_artifacts(
                    self.rack, k, trace, path.read_text(encoding="utf-8").splitlines()
                )
            if run and review and review.step.intent:
                await self.store.log(self.rack, k, trace, "proposal", intent=review.step.intent)
            if run and outcome != "drift":
                await self.macros.finish(run, ok, reason, pending_review, now_ms() - started)
                if not self.auto_cruise_enabled or (not run.active and not f.data.patrol_enabled):
                    f.active = False
                    f.refresh(now_ms())
            elif run:
                await self.macros.save(run)
            await self.store.save_slots(self.rack, [slot.data for slot in self.slots.values()])
            await self.store.log(self.rack, k, trace, outcome, reason=reason, state=f.data.state)
            self.hub.emit(
                "trace.step", k, dict(trace_id=trace, status=outcome, macro_run_id=w.run_id)
            )
            self.slot_event(k)

    async def _worker(self) -> None:
        while True:
            now = now_ms()
            for key, fsm in self.slots.items():
                if fsm.data.state == SlotState.COOLDOWN and now >= fsm.data.cooldown_until_ms:
                    fsm.refresh(now)
                    self.slot_event(key)
            if self.ready and (self.auto_cruise_enabled or self.macros.queue):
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
            with suppress(WorkWithdrawn):
                async with self.arb.window(expected=next_work) as work:
                    await self._dispatch(work, delay, think_ms)

    async def _dispatch(self, work: Work, delay: float, think_ms: float) -> None:
        if not self._allowed(work):
            await self.store.log(self.rack, work.slot_id, work.trace, "skipped")
            self.broadcast()
            return
        self.current = work
        self.broadcast()
        try:

            async def grant(expired: bool) -> None:
                await self._execute(work, expired, delay, think_ms)

            await self.scheduler.dispatch(work, time.monotonic(), grant)
        finally:
            self.current = None
            if not self.auto_cruise_enabled and not self.arb.queue and not self.macros.queue:
                self.invalidate_surveys()
                self.scheduler.current = None
                self.scheduler.remaining = 0
            self.broadcast()
