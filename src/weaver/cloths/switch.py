from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

import httpx

from ..clients.camera import now_ms
from ..models import SlotSnapshot
from ..scheduler.arbiter import trace_id
from . import proxy
from .models import MountChoice

if TYPE_CHECKING:
    from ..runtime.orchestrator import MultiSlotOrchestrator


class SwitchConflictError(RuntimeError):
    """机柜冻结或机位忙碌，无法切换载体。"""


class SwitchProviderOfflineError(ValueError):
    """魔法布服务未注册或已离线。"""


class SwitchUnconfirmedError(RuntimeError):
    """载体切换未获设备确认，已暂停机位。"""


@contextmanager
def reserve_slot_switch(rt: MultiSlotOrchestrator, key: str) -> Iterator[SlotSnapshot]:
    if key not in rt.slots:
        raise KeyError(f"未知机位: {key}")
    if rt.arb.frozen or rt.gw.stopped.is_set():
        raise SwitchConflictError("机柜已冻结")
    if rt.busy(key):
        raise SwitchConflictError("机位正在切换、执行动作或有未结束的宏")
    # 检查和占位之间没有 await。等待外部回执期间只隔离本槽，不占龙门。
    rt.switching.add(key)
    try:
        yield rt.slots[key].data
    finally:
        rt.switching.discard(key)
        rt.arb.changed.set()


async def publish_carrier_switch(
    rt: MultiSlotOrchestrator, slot: SlotSnapshot, *, uncertain: bool = False
) -> SlotSnapshot:
    key = slot.slot_id
    ts = now_ms()
    slot.carrier_changed_ms = ts
    rt.invalidate_surveys()
    rt.pending.pop(key, None)
    rt.watcher.previous.pop(key, None)
    rt.watcher.scores.pop(key, None)
    if uncertain:
        # 超时无法判断设备端是否完成了切换，需核对画面后再恢复。
        slot.paused = True
    if key in rt.slots:
        rt.slots[key].active = False
        rt.slots[key].refresh(ts)
    await rt.store.save_slot(rt.rack, slot)
    if key in rt.slots:
        rt.slot_event(key)
    return slot


async def mount_magic_cloth(
    rt: MultiSlotOrchestrator, slot_id: str, choice: MountChoice
) -> SlotSnapshot:
    with reserve_slot_switch(rt, slot_id) as slot:
        provider = rt.cloths.get(choice.provider_id)
        if not provider:
            raise SwitchProviderOfflineError(f"魔法布服务未注册或已离线: {choice.provider_id}")
        try:
            receipt = await proxy.mount(provider, slot_id, choice)
        except proxy.Rejected:
            raise
        except (httpx.HTTPError, ValueError, asyncio.CancelledError) as exc:
            await publish_carrier_switch(rt, slot, uncertain=True)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise SwitchUnconfirmedError(f"挂载未确认，机位已暂停，请核对设备画面再恢复: {exc}") from exc
        slot.target_kind = "magic_cloth"
        slot.control_mode = "macro"
        slot.cloth_provider_id = provider.provider_id
        slot.cloth_backend = receipt.backend
        slot.cartridge_id = receipt.cloth_id
        slot.cloth_seed = receipt.seed
        slot.cloth_route = receipt.route
        slot.cloth_params = receipt.params
        return await publish_carrier_switch(rt, slot)


async def unmount_magic_cloth(
    rt: MultiSlotOrchestrator, slot_id: str
) -> tuple[SlotSnapshot, bool, bool]:
    with reserve_slot_switch(rt, slot_id) as slot:
        if slot.target_kind != "magic_cloth":
            return slot, True, False
        provider = rt.cloths.get(slot.cloth_provider_id or "")
        confirmed = provider is not None and await proxy.unmount(provider, slot_id)
        if not confirmed:
            await rt.store.log(
                rt.rack,
                slot_id,
                trace_id(),
                "cloth.unmount.unconfirmed",
                provider_id=slot.cloth_provider_id,
            )
        slot.target_kind = "web_mock"
        slot.control_mode = "patrol"
        slot.cartridge_id = rt.cfg.scheduler.policies.get(slot_id, rt.cfg.policy)
        slot.cloth_provider_id = slot.cloth_backend = slot.cloth_seed = slot.cloth_route = None
        slot.cloth_params = {}
        result = await publish_carrier_switch(rt, slot, uncertain=not confirmed)
        return result, confirmed, True
