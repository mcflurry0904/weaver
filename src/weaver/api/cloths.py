import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException

from ..clients.camera import now_ms
from ..cloths import proxy
from ..cloths.models import MountChoice, ProviderRegistration
from ..models import SlotSnapshot
from ..runtime.orchestrator import MultiSlotOrchestrator
from ..scheduler.arbiter import trace_id


def cloth_routes(app: FastAPI, rt: MultiSlotOrchestrator) -> None:
    providers = "/api/v1/cloths/providers"
    mount_path = "/api/v1/racks/{rack_id}/slots/{slot_id}/mount-cloth"
    registry = rt.cloths

    @app.post(providers + "/register")
    async def register(body: ProviderRegistration) -> dict[str, Any]:
        expiry = registry.register(body)
        rt.schedule_reconcile_provider(body.provider_id)
        return dict(provider_id=body.provider_id, expires_at_ms=expiry)

    @app.post(providers + "/{provider_id}/heartbeat")
    async def heartbeat(provider_id: str) -> dict[str, Any]:
        expiry = registry.heartbeat(provider_id)
        if expiry is None:
            raise HTTPException(404, "租约已失效，请重新注册")
        return dict(provider_id=provider_id, expires_at_ms=expiry)

    @app.delete(providers + "/{provider_id}")
    async def unregister(provider_id: str) -> dict[str, str]:
        if not registry.remove(provider_id):
            raise HTTPException(404, "未知服务")
        return dict(provider_id=provider_id)

    @app.get(providers)
    async def services() -> list[dict[str, Any]]:
        return registry.providers()

    @app.get("/api/v1/cloths/catalog")
    async def catalog() -> list[dict[str, Any]]:
        return registry.catalog()

    @contextmanager
    def reserve(rack: str, key: str) -> Iterator[SlotSnapshot]:
        if rack != rt.rack or key not in rt.slots:
            raise HTTPException(404, "未知机柜或机位")
        if rt.arb.frozen or rt.gw.stopped.is_set():
            raise HTTPException(409, "机柜已冻结")
        if rt.busy(key):
            raise HTTPException(409, "机位正在切换、执行动作或有未结束的宏")
        # 检查和占位之间没有 await。等待外部回执期间只隔离本槽，不占龙门。
        rt.switching.add(key)
        try:
            yield rt.slots[key].data
        finally:
            rt.switching.remove(key)
            rt.arb.changed.set()

    async def publish(slot: SlotSnapshot, *, uncertain: bool = False) -> SlotSnapshot:
        key = slot.slot_id
        slot.carrier_changed_ms = now_ms()
        rt.invalidate_surveys()
        rt.pending.pop(key, None)
        rt.watcher.previous.pop(key, None)
        rt.watcher.scores.pop(key, None)
        if uncertain:
            # 超时无法判断设备端是否完成了切换，需核对画面后再恢复。
            slot.paused = True
        if key in rt.slots:
            rt.slots[key].active = False
            rt.slots[key].refresh(now_ms())
        await rt.store.save_slot(rt.rack, slot)
        if key in rt.slots:
            rt.slot_event(key)
        return slot

    @app.post(mount_path)
    async def mount(rack_id: str, slot_id: str, body: MountChoice) -> SlotSnapshot:
        with reserve(rack_id, slot_id) as slot:
            provider = registry.get(body.provider_id)
            if not provider:
                raise HTTPException(404, "魔法布服务未注册或已离线")
            try:
                receipt = await proxy.mount(provider, slot_id, body)
            except proxy.Rejected as exc:
                raise HTTPException(422, str(exc)) from exc
            except (httpx.HTTPError, ValueError, asyncio.CancelledError) as exc:
                await publish(slot, uncertain=True)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                raise HTTPException(502, "挂载未确认，机位已暂停，请核对设备画面再恢复") from exc
            slot.target_kind = "magic_cloth"
            slot.control_mode = "macro"
            slot.cloth_provider_id = provider.provider_id
            slot.cloth_backend = receipt.backend
            slot.cartridge_id = receipt.cloth_id
            slot.cloth_seed = receipt.seed
            slot.cloth_route = receipt.route
            slot.cloth_params = receipt.params
            result = await publish(slot)
            rt.brain.mark_human_activity(slot_id, "mount_cloth")
            return result

    @app.delete(mount_path)
    async def unmount(rack_id: str, slot_id: str) -> SlotSnapshot:
        with reserve(rack_id, slot_id) as slot:
            if slot.target_kind != "magic_cloth":
                return slot
            provider = registry.get(slot.cloth_provider_id or "")
            confirmed = provider is not None and await proxy.unmount(provider, slot_id)
            if not confirmed:
                await rt.store.log(
                    rack_id,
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
            result = await publish(slot, uncertain=not confirmed)
            rt.brain.mark_human_activity(slot_id, "unmount_cloth")
            return result
