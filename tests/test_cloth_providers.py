import asyncio
import json

import cv2
import httpx
import numpy as np
from test_admin_api import SINGLE
from test_admin_api import admin as admin
from test_macros import cabinet as cabinet
from test_macros import tick
from test_runner_e2e_mock import rack as rack

from weaver.api.app import create_app
from weaver.cloths import registry
from weaver.scheduler.arbiter import Work

PROVIDERS = "/api/v1/cloths/providers"
REGISTER = PROVIDERS + "/register"
CATALOG = "/api/v1/cloths/catalog"
MACROS = "/api/v1/macros"
MOUNT = SINGLE + "/mount-cloth"
ID = "cloth.test-1"
HEARTBEAT = f"{PROVIDERS}/{ID}/heartbeat"
SLOT = "phone_01"
CHOICE = dict(provider_id=ID, cloth_id="training", route="dot", seed=571, params={"theme": "ink"})
PROFILE = dict(provider_id=ID, cartridge_id="training", target_kind="magic_cloth")
GOAL = dict(skill="play_whack", params={"rounds": 1})


def provider():
    return dict(
        provider_id=ID,
        name="训练布服务",
        base_url="http://cloth.test:8795/",
        ttl_sec=4,
        slot_bindings=[SLOT],
        cloths=[
            dict(
                cloth_id="training",
                label="动态目标",
                routes=["home", "dot"],
                default_route="home",
                params_schema={
                    "type": "object",
                    "properties": {"theme": {"type": "string", "enum": ["ink"]}},
                    "additionalProperties": False,
                },
                skills=[
                    dict(
                        skill="play_whack",
                        label="追光连击",
                        parameters={
                            "type": "object",
                            "properties": {"rounds": {"type": "integer", "minimum": 1}},
                            "required": ["rounds"],
                            "additionalProperties": False,
                        },
                    ),
                    dict(skill="unique_skill", label="自定义技能", parameters={"type": "object"}),
                ],
            ),
            dict(
                cloth_id="demo",
                label="演示布",
                routes=["page"],
                default_route="page",
                internal=True,
                description="内部验证",
            ),
        ],
    )


def ack(**changes):
    return (
        dict(
            mounted=True,
            slot_id=SLOT,
            cloth_id="training",
            route="dot",
            seed=571,
            params={"theme": "ink"},
            deep_link="magiccloth://open/training",
            backend="mock",
            mounted_at_ms=77,
        )
        | changes
    )


async def test_lease_and_re_registration(admin, monkeypatch):
    c, rt = admin
    now = 1000
    monkeypatch.setattr(registry, "now_ms", lambda: now)
    assert (await c.post(HEARTBEAT)).status_code == 404
    assert (await c.get(CATALOG)).json() == []
    events = rt.hub.stream(None, rt.snapshot)
    await anext(events)
    assert (await c.post(REGISTER, json=provider())).json()["expires_at_ms"] == 5000
    assert "cloth.catalog.updated" in await anext(events)
    items = (await c.get(CATALOG)).json()
    assert len(items) == 2 and items[0]["online"] and items[0]["provider_name"] == "训练布服务"
    assert items[1]["internal"] and items[1]["description"] == "内部验证"
    assert (await c.get(PROVIDERS)).json()[0]["base_url"] == "http://cloth.test:8795"
    now = 3000
    assert (await c.post(HEARTBEAT)).json()["expires_at_ms"] == 7000
    now = 5001
    assert len((await c.get(CATALOG)).json()) == 2
    now = 7000
    assert (await c.get(CATALOG)).json() == []
    assert '"online": false' in await anext(events)
    assert not (await c.get(PROVIDERS)).json()[0]["online"]
    assert (await c.post(HEARTBEAT)).status_code == 404
    assert (await c.get(MACROS + "/catalog", params=PROFILE)).json() == []
    assert (await c.post(MOUNT, json=CHOICE)).status_code == 404
    assert (await c.post(REGISTER, json=provider())).status_code == 200
    assert '"online": true' in await anext(events)
    assert (await c.delete(f"{PROVIDERS}/{ID}")).status_code == 200
    assert '"online": false' in await anext(events)
    assert (await c.delete(f"{PROVIDERS}/{ID}")).status_code == 404
    await events.aclose()
    await c.post(REGISTER, json=provider())
    now += 65000
    assert (await c.get(PROVIDERS)).json() == []


async def test_registration_and_request_validation(admin):
    c, _ = admin
    for bad in [
        {"base_url": "http://test?x=y"},
        {"ttl_sec": 0},
        {"slot_bindings": {}},
        {"cloths": provider()["cloths"] * 2},
    ]:
        assert (await c.post(REGISTER, json=provider() | bad)).status_code == 422
    for fields in [
        {"default_route": "missing"},
        {"routes": ["home", "home"]},
        {"params_schema": {"type": "invalid"}},
        {"skills": provider()["cloths"][0]["skills"] * 2},
    ]:
        metadata = provider()
        metadata["cloths"][0].update(fields)
        assert (await c.post(REGISTER, json=metadata)).status_code == 422
    await c.post(REGISTER, json=provider())
    for bad in [
        {"params": {"theme": "sky"}},
        {"params": {"theme": 33}},
        {"route": "missing"},
        {"cloth_id": "unknown"},
        {"seed": "7"},
        {"seed": True},
    ]:
        assert (await c.post(MOUNT, json=CHOICE | bad)).status_code == 422
    assert (await c.post(MOUNT.replace(SLOT, "absent"), json=CHOICE)).status_code == 404
    assert (
        await c.patch(SINGLE + "/profile", json={"target_kind": "magic_cloth"})
    ).status_code == 422
    assert (
        await c.patch(SINGLE + "/profile", json={"cartridge_id": "training"})
    ).status_code == 422
    items = (await c.get(MACROS + "/catalog", params=PROFILE)).json()
    assert [s["skill"] for s in items] == ["play_whack", "unique_skill"]
    assert items[0]["parameters"] == provider()["cloths"][0]["skills"][0]["parameters"]
    assert items[1]["unavailable_reason"]
    await c.post(REGISTER, json=provider() | {"provider_id": "elsewhere"})
    assert len((await c.get(MACROS + "/catalog", params=PROFILE)).json()) == 2
    assert (await c.post(MACROS + "/parse", json=PROFILE | {"text": "给A点赞"})).status_code in (404, 405)


async def test_switching_is_exclusive_and_persisted(admin, monkeypatch):
    c, rt = admin
    rt.cfg.scheduler.policies[SLOT] = "feed_scroll"
    await c.post(REGISTER, json=provider())
    started = asyncio.Event()
    finish = asyncio.Event()
    calls = []

    async def service(self, request):
        calls.append(request.url.path)
        assert request.method == "POST" and request.url.host == "cloth.test"
        if request.url.path.endswith("/mount"):
            assert json.loads(request.content) == dict(
                cloth_id="training", route="dot", seed=571, params={"theme": "ink"}
            )
            started.set()
            await finish.wait()
            return httpx.Response(200, json=ack())
        assert not request.content
        return httpx.Response(200, json={"mounted": False, "slot_id": SLOT})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", service)
    events = rt.hub.stream(SLOT, rt.snapshot)
    await anext(events)
    rt.current = Work(SLOT)
    assert (await c.post(MOUNT, json=CHOICE)).status_code == 409
    rt.current = None
    async with asyncio.timeout(5):
        first = asyncio.create_task(c.post(MOUNT, json=CHOICE))
        await started.wait()
        assert not rt._allowed(Work(SLOT))
        assert (await c.post(MOUNT, json=CHOICE)).status_code == 409
        assert (await c.delete(MOUNT)).status_code == 409
        assert (await c.post(SINGLE + "/resume")).status_code == 409
        assert (await c.post(SINGLE + "/tasks", json={})).status_code == 409
        assert (await c.post(SINGLE + "/macros", json={"skill": "target_burst"})).status_code == 409
        assert (
            await c.patch(SINGLE + "/profile", json={"control_mode": "macro"})
        ).status_code == 409
        finish.set()
        result = (await first).json()
        assert "event: slot.updated" in await anext(events)
    await events.aclose()
    assert result == (await rt.store.slots(rt.rack))[SLOT].model_dump()
    assert result["target_kind"] == "magic_cloth" and result["cartridge_id"] == "training"
    assert result["control_mode"] == "macro" and result["cloth_provider_id"] == ID
    assert result["cloth_route"] == "dot" and result["cloth_seed"] == 571
    assert result["cloth_params"] == {"theme": "ink"} and "deep_link" not in result
    assert (await c.patch(SINGLE + "/profile", json={"control_mode": "patrol"})).status_code == 422
    for bad in [
        GOAL | {"params": {"rounds": 0}},
        GOAL | {"params": {"rounds": 1, "x": 42}},
        {"skill": "unique_skill"},
        {"skill": "target_burst"},
    ]:
        assert (await c.post(SINGLE + "/macros", json=bad)).status_code == 422
    run = (await c.post(SINGLE + "/macros", json=GOAL)).json()
    assert run["label"] == "追光连击" and run["steps"][0]["policy"] == "target_grid"
    assert (await c.delete(MOUNT)).status_code == 409
    assert (await c.post(MOUNT, json=CHOICE)).status_code == 409
    await c.post(MACROS + "/" + run["run_id"] + "/cancel")
    result = (await c.delete(MOUNT)).json()
    assert result["cartridge_id"] == "feed_scroll" and result["cloth_provider_id"] is None
    assert result["target_kind"] == "web_mock" and result["cloth_params"] == {}
    assert calls == ["/api/v1/slots/phone_01/mount", "/api/v1/slots/phone_01/unmount"]


async def test_remote_errors_and_offline_unmount(admin, monkeypatch):
    c, rt = admin
    await c.post(REGISTER, json=provider())
    responses = [
        httpx.Response(422),
        httpx.Response(503),
        httpx.Response(200, json=ack(slot_id="phone_02")),
        httpx.Response(200, json=ack()),
        httpx.Response(200, json=ack()),
    ]

    async def service(self, request):
        if request.url.path.endswith("/unmount"):
            raise httpx.ConnectError("offline")
        return responses.pop(0)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", service)
    for status in (422, 502, 502):
        assert (await c.post(MOUNT, json=CHOICE)).status_code == status
        assert rt.slots[SLOT].data.patrol_enabled
        assert rt.slots[SLOT].data.paused == (status == 502)
        await c.post(SINGLE + "/resume")
    for disconnect in (False, True):
        assert (await c.post(MOUNT, json=CHOICE)).status_code == 200
        if disconnect:
            await c.delete(f"{PROVIDERS}/{ID}")
        restored = (await c.delete(MOUNT)).json()
        assert restored["target_kind"] == "web_mock" and restored["paused"]
        assert (await rt.store.slots(rt.rack))[SLOT].cloth_route is None
        await c.post(SINGLE + "/resume")


async def test_pending_manual_command_cannot_cross_mount(admin, monkeypatch):
    c, rt = admin
    await c.post(REGISTER, json=provider())
    started, finish = asyncio.Event(), asyncio.Event()
    original = rt.store.log

    async def log(rack, key, trace, event, **data):
        await original(rack, key, trace, event, **data)
        if event == "queued":
            started.set()
            await finish.wait()

    async def service(self, request):
        return httpx.Response(200, json=ack())

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", service)
    monkeypatch.setattr(rt.store, "log", log)
    async with asyncio.timeout(5):
        task = asyncio.create_task(c.post(SINGLE + "/tasks", json={"policy": "target_grid"}))
        await started.wait()
        assert (await c.post(MOUNT, json=CHOICE)).status_code == 200
        finish.set()
        assert (await task).status_code == 409
    assert not rt.arb.queue


async def test_provider_hitl_uses_camera_and_gateway_only(cabinet, rack, monkeypatch):
    rt, engine, slot = cabinet
    requests = []
    original = httpx.AsyncHTTPTransport.handle_async_request

    async def service(self, request):
        if request.url.host != "cloth.test":
            return await original(self, request)
        requests.append(request.url.path)
        return httpx.Response(200, json=ack())

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(rt.cfg, rt)), base_url="http://test"
    ) as c:
        await c.post(REGISTER, json=provider())
        assert (await c.post(MOUNT, json=CHOICE)).status_code == 200
        rt._schedule()
        assert not rt.arb.ready
        result = (await c.post(SINGLE + "/macros", json=GOAL)).json()
        run = engine.get(result["run_id"])
        await tick(rt)
        assert run.status == "AWAITING_APPROVAL" and not rack.taps
        await engine.decide(run.run_id, "approve", run.current.trace_id)
        await tick(rt)
        assert run.status == "COMPLETED" and len(rack.taps) == 1
        assert requests == ["/api/v1/slots/phone_01/mount"]
        step, preview = (await c.get(SINGLE + "/timeline")).json()[:2]
        assert step["step_id"] == preview["step_id"] and step["trace_id"] != preview["trace_id"]
        assert preview["after_url"] is None and step["after_url"] != step["before_url"]
        images = []
        for key in ("before_url", "after_url", "overlay_url"):
            response = await c.get(step[key])
            assert response.status_code == 200 and step["trace_id"] in step[key]
            image = cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR)
            assert image.shape[0] > 2 * image.shape[1]
            images.append(image)
        assert not np.array_equal(images[0], images[1])
        assert not np.array_equal(images[0], images[2])
        assert (await c.get("/api/v1/slots/" + slot.slot_id + "/latest-overlay.png")).content == (
            await c.get(step["overlay_url"])
        ).content


async def test_reconcile_provider_protects_switching_and_rechecks_slot(admin, monkeypatch):
    """WB-M2: reconcile_provider 挂载窗口必须占用 rt.switching 并在持久化前复核槽位归属。"""
    c, rt = admin
    await c.post(REGISTER, json=provider())
    slot = rt.slots[SLOT].data
    slot.target_kind = "magic_cloth"
    slot.cloth_provider_id = ID
    slot.cartridge_id = "training"
    slot.cloth_route = "dot"
    slot.cloth_seed = 571
    slot.cloth_params = {"theme": "ink"}
    slot.cloth_backend = "adb"

    mount_started = asyncio.Event()
    mount_release = asyncio.Event()

    async def slow_mount(self, request):
        if request.url.host == "cloth.test" and request.url.path.endswith("/mount"):
            mount_started.set()
            await mount_release.wait()
            return httpx.Response(200, json=ack(backend="mock"))
        return httpx.Response(404)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", slow_mount)

    task = asyncio.create_task(rt.reconcile_provider(ID))
    await asyncio.wait_for(mount_started.wait(), timeout=2.0)

    # 挂载期间必须占用 rt.switching，阻断并发 unmount / mount
    assert SLOT in rt.switching
    assert rt.busy(SLOT) is True
    assert (await c.delete(MOUNT)).status_code == 409

    # 模拟在回包前槽位已切换为非本 provider 的 web_mock，reconcile 回包不得覆盖写入
    slot.target_kind = "web_mock"
    slot.cloth_provider_id = None
    slot.cloth_backend = None
    mount_release.set()
    await task

    assert SLOT not in rt.switching
    assert slot.cloth_backend is None
    assert rt.arb.changed.is_set()
