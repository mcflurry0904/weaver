import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from ..clients.camera import now_ms
from ..clients.gateway import GatewayClient
from ..config import PowerConfig
from ..models import PowerControlMode, PowerReading
from ..scheduler.arbiter import trace_id
from ..scheduler.fsm import SlotStateMachine
from ..storage.store import StateStore


@dataclass(frozen=True)
class PowerOverrideRevoked:
    slot_id: str
    previous_mode: PowerControlMode
    reason: Literal["thermal_high", "battery_full"]
    temp_c: float | None = None
    battery_pct: float | None = None


class PowerThermalGuard:
    def __init__(
        self,
        config: PowerConfig,
        slots: dict[str, SlotStateMachine],
        gateway: GatewayClient,
        store: StateStore,
    ):
        self.cfg = config
        self.slots = slots
        self.gw = gateway
        self.store = store
        self.demand: set[str] = set()
        self.lock = asyncio.Lock()
        self._pending_revocations: list[PowerOverrideRevoked] = []
        self._revoked_stops: set[str] = set()
        self.on_change: Callable[[str], None] | None = None

    def refresh_demand(self, key: str) -> None:
        if key not in self.slots:
            return
        s = self.slots[key].data
        if s.power_mode != PowerControlMode.AUTO or key in self._revoked_stops:
            self.demand.discard(key)
            return
        if s.battery_pct is not None and s.battery_pct >= self.cfg.stop_pct:
            self.demand.discard(key)
        elif s.charging or (s.battery_pct is not None and s.battery_pct <= self.cfg.start_pct):
            self.demand.add(key)
        else:
            self.demand.discard(key)

    def ingest(self, readings: dict[str, PowerReading]) -> list[PowerOverrideRevoked]:
        revoked: list[PowerOverrideRevoked] = []
        for key, reading in readings.items():
            if key not in self.slots:
                continue
            fsm = self.slots[key]
            s = fsm.data
            if "charging" in reading.model_fields_set:
                s.charging = reading.charging
            if "fan_rpm" in reading.model_fields_set:
                s.fan_rpm = reading.fan_rpm
            if reading.temp_c is not None:
                s.temp_c = reading.temp_c
                if s.temp_c >= self.cfg.temp_high_c:
                    fsm.thermal(True, now_ms())
                elif s.temp_c <= self.cfg.temp_recover_c:
                    fsm.thermal(False, now_ms())
            if reading.battery_pct is not None:
                s.battery_pct = reading.battery_pct
            if not s.charging or s.power_mode != PowerControlMode.AUTO:
                self._revoked_stops.discard(key)

            # 红线 1：高温熔断优先，立即撤回人工强制充电并退回 auto。
            if s.power_mode == PowerControlMode.FORCE_ON and (
                s.hot or (s.temp_c is not None and s.temp_c >= self.cfg.temp_high_c)
            ):
                if not s.hot:
                    fsm.thermal(True, now_ms())
                s.power_mode = PowerControlMode.AUTO
                if s.charging:
                    self._revoked_stops.add(key)
                event = PowerOverrideRevoked(
                    slot_id=key,
                    previous_mode=PowerControlMode.FORCE_ON,
                    reason="thermal_high",
                    temp_c=s.temp_c,
                    battery_pct=s.battery_pct,
                )
                revoked.append(event)
                self._pending_revocations.append(event)
                if s.battery_pct is not None and s.battery_pct <= self.cfg.start_pct:
                    self.demand.add(key)
                else:
                    self.demand.discard(key)
            # 红线 2：满电自动释放，防止人工强制充电过充。
            elif (
                s.power_mode == PowerControlMode.FORCE_ON
                and s.battery_pct is not None
                and s.battery_pct >= self.cfg.manual_charge_cutoff_pct
            ):
                s.power_mode = PowerControlMode.AUTO
                self.demand.discard(key)
                if s.charging:
                    self._revoked_stops.add(key)
                event = PowerOverrideRevoked(
                    slot_id=key,
                    previous_mode=PowerControlMode.FORCE_ON,
                    reason="battery_full",
                    temp_c=s.temp_c,
                    battery_pct=s.battery_pct,
                )
                revoked.append(event)
                self._pending_revocations.append(event)
            elif s.power_mode in (PowerControlMode.FORCE_ON, PowerControlMode.FORCE_OFF):
                self.demand.discard(key)
            elif key in self._revoked_stops:
                self.demand.discard(key)
            elif s.battery_pct is not None and s.battery_pct >= self.cfg.stop_pct:
                self.demand.discard(key)
            elif s.charging or (s.battery_pct is not None and s.battery_pct <= self.cfg.start_pct):
                self.demand.add(key)
        return revoked

    async def flush_revocations(self, trace: str | None = None) -> list[PowerOverrideRevoked]:
        pending = list(self._pending_revocations)
        self._pending_revocations.clear()
        for rev in pending:
            await self.store.log(
                self.gw.rack,
                rev.slot_id,
                trace or trace_id(),
                "power.override_revoked",
                previous_mode=rev.previous_mode.value,
                mode=PowerControlMode.AUTO.value,
                reason=rev.reason,
                temp_c=rev.temp_c,
                battery_pct=rev.battery_pct,
            )
            if rev.slot_id in self.slots:
                await self.store.save_slot(self.gw.rack, self.slots[rev.slot_id].data)
        return pending

    def plan(self, *, auto_enabled: bool = True) -> list[tuple[str, bool]]:
        def order(k: str) -> tuple[bool, float, str]:
            pct = self.slots[k].data.battery_pct
            # 已经启充的槽位保持名额，空位才按剩余电量补入。
            return (not self.slots[k].data.charging, 101 if pct is None else pct, k)

        # 红线 3：force_on 计入并发配额，总上限不得被突破。
        forced_on = [
            k
            for k, f in self.slots.items()
            if f.data.power_mode == PowerControlMode.FORCE_ON and not f.data.hot
        ]
        wanted_forced = sorted(forced_on, key=order)[: self.cfg.max_concurrent_charging]

        if auto_enabled:
            remaining = max(0, self.cfg.max_concurrent_charging - len(wanted_forced))
            auto_eligible = [
                k
                for k in self.demand
                if k in self.slots
                and self.slots[k].data.power_mode == PowerControlMode.AUTO
                and not self.slots[k].data.hot
                and k not in self._revoked_stops
            ]
            wanted_auto = sorted(auto_eligible, key=order)[:remaining]
            wanted_order = wanted_forced + wanted_auto
            wanted = set(wanted_order)
            stops = [
                (k, False) for k, f in self.slots.items() if f.data.charging and k not in wanted
            ]
            starts = [(k, True) for k in wanted_order if not self.slots[k].data.charging]
            return stops + starts

        forced_set = set(wanted_forced)
        stops = [
            (k, False)
            for k, f in self.slots.items()
            if f.data.charging
            and (
                f.data.hot
                or f.data.power_mode == PowerControlMode.FORCE_OFF
                or k in self._revoked_stops
                or (f.data.power_mode == PowerControlMode.FORCE_ON and k not in forced_set)
            )
        ]
        stop_keys = {k for k, _ in stops}
        charging_after_stops = sum(
            1 for k, f in self.slots.items() if f.data.charging and k not in stop_keys
        )
        available = max(0, self.cfg.max_concurrent_charging - charging_after_stops)
        starts = [
            (k, True) for k in wanted_forced if not self.slots[k].data.charging
        ][:available]
        return stops + starts

    async def reconcile_unlocked(
        self,
        *,
        can_start: Callable[[], bool] | None = None,
        can_write: Callable[[], bool] | None = None,
        auto_enabled: Callable[[], bool] | None = None,
        target_slots: set[str] | None = None,
    ) -> None:
        await self.flush_revocations()
        # Recompute after every acknowledgement; never enable before required stops.
        for _ in range(2 * len(self.slots)):
            if can_write is not None and not can_write():
                break
            use_auto = True if auto_enabled is None else auto_enabled()
            changes = self.plan(auto_enabled=use_auto)
            if target_slots is not None:
                changes = [(k, e) for k, e in changes if k in target_slots]
            if not changes or self.gw.power_supported is False or self.gw.stopped.is_set():
                break
            key, enabled = changes[0]
            # 软暂停仍需停充保护。每次回执后重查，避免暂停期间补入候充机位。
            if enabled and can_start is not None and not can_start():
                break
            trace = trace_id()
            result = await self.gw.charge(trace, key, enabled)
            if result is None:
                await self.store.log(self.gw.rack, key, trace, "power.unavailable")
                break
            self.slots[key].data.charging = result.charging
            if not result.charging:
                self._revoked_stops.discard(key)
            await self.store.log(
                self.gw.rack,
                key,
                trace,
                "power.changed",
                **result.model_dump(),
                power_mode=self.slots[key].data.power_mode.value,
            )
            await self.store.save_slot(self.gw.rack, self.slots[key].data)
            if self.on_change is not None:
                self.on_change(key)

    async def reconcile(
        self,
        *,
        can_start: Callable[[], bool] | None = None,
        can_write: Callable[[], bool] | None = None,
        auto_enabled: Callable[[], bool] | None = None,
        target_slots: set[str] | None = None,
    ) -> None:
        async with self.lock:
            await self.reconcile_unlocked(
                can_start=can_start,
                can_write=can_write,
                auto_enabled=auto_enabled,
                target_slots=target_slots,
            )
