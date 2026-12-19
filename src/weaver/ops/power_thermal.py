import asyncio

from ..clients.camera import now_ms
from ..clients.gateway import GatewayClient
from ..config import PowerConfig
from ..models import PowerReading
from ..scheduler.arbiter import trace_id
from ..scheduler.fsm import SlotStateMachine
from ..storage.store import StateStore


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

    def ingest(self, readings: dict[str, PowerReading]) -> None:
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
            if s.battery_pct is not None and s.battery_pct >= self.cfg.stop_pct:
                self.demand.discard(key)
            elif s.charging or (s.battery_pct is not None and s.battery_pct <= self.cfg.start_pct):
                self.demand.add(key)

    def plan(self) -> list[tuple[str, bool]]:
        eligible = [k for k in self.demand if not self.slots[k].data.hot]

        def order(k: str) -> tuple[bool, float, str]:
            pct = self.slots[k].data.battery_pct
            # 已经启充的槽位保持名额，空位才按剩余电量补入。
            return (not self.slots[k].data.charging, 101 if pct is None else pct, k)

        wanted = sorted(eligible, key=order)[: self.cfg.max_concurrent_charging]
        stops = [(k, False) for k, f in self.slots.items() if f.data.charging and k not in wanted]
        starts = [(k, True) for k in wanted if not self.slots[k].data.charging]
        return stops + starts

    async def reconcile(self) -> None:
        async with self.lock:
            # Recompute after every acknowledgement; never enable before required stops.
            for _ in range(2 * len(self.slots)):
                changes = self.plan()
                if not changes or self.gw.power_supported is False or self.gw.stopped.is_set():
                    break
                key, enabled = changes[0]
                trace = trace_id()
                result = await self.gw.charge(trace, key, enabled)
                if result is None:
                    await self.store.log(self.gw.rack, key, trace, "power.unavailable")
                    break
                self.slots[key].data.charging = result.charging
                await self.store.log(
                    self.gw.rack, key, trace, "power.changed", **result.model_dump()
                )
                await self.store.save_slot(self.gw.rack, self.slots[key].data)
