from typing import Any

from fastapi import FastAPI, HTTPException

from ..cloths import proxy
from ..cloths.models import MountChoice, ProviderRegistration
from ..cloths.switch import (
    SwitchConflictError,
    SwitchProviderOfflineError,
    SwitchUnconfirmedError,
    mount_magic_cloth,
    unmount_magic_cloth,
)
from ..models import SlotSnapshot
from ..runtime.orchestrator import MultiSlotOrchestrator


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

    @app.post(mount_path)
    async def mount(rack_id: str, slot_id: str, body: MountChoice) -> SlotSnapshot:
        if rack_id != rt.rack or slot_id not in rt.slots:
            raise HTTPException(404, "未知机柜或机位")
        try:
            result = await mount_magic_cloth(rt, slot_id, body)
        except SwitchConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except SwitchProviderOfflineError as exc:
            raise HTTPException(404, "魔法布服务未注册或已离线") from exc
        except proxy.Rejected as exc:
            raise HTTPException(422, str(exc)) from exc
        except SwitchUnconfirmedError as exc:
            raise HTTPException(502, "挂载未确认，机位已暂停，请核对设备画面再恢复") from exc
        rt.brain.mark_human_activity(slot_id, "mount_cloth")
        return result

    @app.delete(mount_path)
    async def unmount(rack_id: str, slot_id: str) -> SlotSnapshot:
        if rack_id != rt.rack or slot_id not in rt.slots:
            raise HTTPException(404, "未知机柜或机位")
        try:
            result, _confirmed, changed = await unmount_magic_cloth(rt, slot_id)
        except SwitchConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        if changed:
            rt.brain.mark_human_activity(slot_id, "unmount_cloth")
        return result
