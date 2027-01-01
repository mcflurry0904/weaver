from urllib.parse import quote

import httpx

from .models import MountChoice, MountedClothState, ProviderRegistration, check_params


class Rejected(ValueError):
    """远端拒绝挂载，保留原机位档案。"""


def endpoint(provider: ProviderRegistration, slot_id: str) -> str:
    return f"{provider.base_url}/api/v1/slots/{quote(slot_id, safe='')}"


async def mount(
    provider: ProviderRegistration, slot_id: str, choice: MountChoice
) -> MountedClothState:
    cloth = next((c for c in provider.cloths if c.cloth_id == choice.cloth_id), None)
    if not cloth:
        raise Rejected("未找到此布匹")
    if choice.route is not None and choice.route not in cloth.routes:
        raise Rejected("布匹路由无效")
    try:
        check_params(cloth.params_schema, choice.params)
    except ValueError as exc:
        raise Rejected(str(exc)) from exc

    # 独立连接，避免向外部服务转发网关的请求头或会话信息。
    async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
        response = await client.post(
            endpoint(provider, slot_id) + "/mount",
            json=choice.model_dump(exclude={"provider_id"}),
        )
    if response.status_code in (404, 422):
        raise Rejected("服务拒绝了布匹、路由、参数或机位，请核对目录")
    response.raise_for_status()
    receipt = MountedClothState.model_validate_json(response.content)
    if (
        receipt.slot_id != slot_id
        or receipt.cloth_id != choice.cloth_id
        or receipt.route != (choice.route or cloth.default_route)
        or receipt.seed != choice.seed
        or receipt.params != choice.params
    ):
        raise ValueError("回执与本次请求不一致")
    return receipt


async def unmount(provider: ProviderRegistration, slot_id: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
            response = await client.post(endpoint(provider, slot_id) + "/unmount")
            return response.is_success and response.json() == {"mounted": False, "slot_id": slot_id}
    except (httpx.HTTPError, ValueError):
        return False
