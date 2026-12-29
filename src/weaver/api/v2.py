import asyncio
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import Field, StrictBool

from ..macros.engine import Conflict
from ..macros.models import MacroGoal, MacroRun
from ..macros.skills import registry
from ..models import Contract, ExecutionMode, SlotSnapshot, TargetKind
from ..ops.emergency_purge import EmergencyPurgeHook, UnarmedPurgeHook
from ..runtime.orchestrator import MultiSlotOrchestrator


class Issue(MacroGoal):
    execution_mode: ExecutionMode | None = None


class Profile(Contract):
    display_label: str | None = Field(None, max_length=48)
    cartridge_id: str | None = Field(None, pattern=r"^[\w-]{1,48}$")
    target_kind: TargetKind | None = None
    default_execution_mode: ExecutionMode | None = None


class Parse(Contract):
    text: str = Field(min_length=1, max_length=640)
    target_kind: TargetKind | None = None
    cartridge_id: str | None = None


class Mode(Contract):
    execution_mode: ExecutionMode


class ReviewRequest(Contract):
    trace_id: str | None = None


class Order(Contract):
    run_ids: list[str]


class Handoff(Contract):
    enabled: StrictBool
    owner: Literal["loom-eval", "loom-arena"] = "loom-eval"


class Stop(Contract):
    confirmed: StrictBool
    reason: str = Field(min_length=1, max_length=256, pattern=r"\S")


def routes(app: FastAPI, rt: MultiSlotOrchestrator) -> None:
    root = "/api/v1/racks/{rack_id}"
    single = root + "/slots/{slot_id}"
    macros = "/api/v1/macros"
    purge: EmergencyPurgeHook = UnarmedPurgeHook()

    def check(rack_id: str, slot_id: str | None = None) -> None:
        if rack_id != rt.rack or slot_id is not None and slot_id not in rt.slots:
            raise HTTPException(404, "未知机柜或机位")

    def writable() -> None:
        if rt.owner or rt.arb.frozen or rt.gw.stopped.is_set():
            raise HTTPException(409, "机柜已冻结或正在评测让路")

    @app.exception_handler(Conflict)
    async def conflict(request: Any, exc: Conflict) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.get("/api/v1/events/stream")
    async def stream(rack_id: str | None = None, slot_id: str | None = None) -> StreamingResponse:
        check(rack_id or rt.rack, slot_id)
        return StreamingResponse(
            rt.hub.stream(slot_id, lambda: rt.snapshot(slot_id)),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
        )

    @app.get(macros + "/catalog")
    async def catalog(
        target_kind: TargetKind | None = None, cartridge_id: str | None = None
    ) -> list[dict[str, Any]]:
        return [
            s.template() for s in registry.skills.values() if s.matches(target_kind, cartridge_id)
        ]

    @app.post(macros + "/parse")
    async def parse(body: Parse) -> MacroGoal:
        try:
            goal = await rt.macros.parser.parse(body.text)
            registry.validate(goal, body.target_kind, body.cartridge_id)
            return goal
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get(root + "/macros")
    async def queue(rack_id: str, slot_id: str | None = None) -> list[dict[str, Any]]:
        check(rack_id, slot_id)
        return rt.queue(slot_id)

    @app.post(single + "/macros", status_code=202)
    async def issue(rack_id: str, slot_id: str, body: Issue) -> MacroRun:
        check(rack_id, slot_id)
        writable()
        s = rt.slots[slot_id].data
        if (
            not rt.ready
            or s.paused
            or s.hot
            or (s.faulted or s.drift)
            and body.skill != "recalibrate_slot"
        ):
            raise HTTPException(409, "机柜或机位暂停")
        try:
            run = await rt.macros.enqueue(
                s, MacroGoal(skill=body.skill, params=body.params), body.execution_mode
            )
            rt.arb.changed.set()
            return run
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get(macros + "/{run_id}")
    async def get_run(run_id: str) -> MacroRun:
        runs = await rt.store.macro_runs(rt.rack, run_id)
        if not runs:
            raise HTTPException(404, "未找到宏")
        return runs[0]

    @app.post(root + "/macros/reorder")
    async def reorder(rack_id: str, body: Order) -> list[dict[str, Any]]:
        check(rack_id)
        writable()
        await rt.macros.reorder(body.run_ids)
        rt.arb.changed.set()
        return rt.queue()

    @app.patch(macros + "/{run_id}/mode")
    async def mode(run_id: str, body: Mode) -> MacroRun:
        writable()
        return await rt.macros.mode(run_id, body.execution_mode)

    @app.post(macros + "/{run_id}/{decision}")
    async def decide(
        run_id: str,
        decision: Literal["approve", "reject", "replan", "cancel"],
        body: ReviewRequest | None = None,
    ) -> MacroRun:
        writable()
        if decision == "approve":
            target = rt.macros.get(run_id).slot_id
            if (
                not rt.ready
                or target not in rt.slots
                or rt.slots[target].data.paused
                or rt.slots[target].data.hot
            ):
                raise HTTPException(409, "调度暂停")
        result = await rt.macros.decide(run_id, decision, body.trace_id if body else None)
        rt.arb.changed.set()
        return result

    @app.patch(single + "/profile")
    async def profile(rack_id: str, slot_id: str, body: Profile) -> SlotSnapshot:
        check(rack_id, slot_id)
        writable()
        s = rt.slots[slot_id].data
        updates = body.model_dump(exclude_none=True)
        if {"target_kind", "cartridge_id"} & updates.keys():
            if slot_id in rt.macros.reserved() or (rt.current and rt.current.slot_id == slot_id):
                raise HTTPException(409, "请先等待当前动作完成并清空该机位的宏")
            if body.target_kind and body.target_kind != s.target_kind and not body.cartridge_id:
                updates["cartridge_id"] = {
                    "web_mock": "target_grid",
                    "magic_cloth": "qq",
                    "real_app": "custom",
                }[body.target_kind]
        for key, value in updates.items():
            setattr(s, key, value)
        await rt.store.save_slot(rt.rack, s)
        rt.slot_event(slot_id)
        return s

    @app.post(root + "/eval-handoff")
    async def handoff(rack_id: str, body: Handoff) -> dict[str, Any]:
        check(rack_id)
        await rt.handoff(body.owner if body.enabled else None)
        return rt.status()

    @app.post(root + "/estop")
    async def stop(rack_id: str, body: Stop) -> dict[str, Any]:
        check(rack_id)
        if not body.confirmed:
            raise HTTPException(422, "需要明确确认急停")
        try:
            return await asyncio.shield(rt.estop(body.reason))
        except (RuntimeError, ValueError, KeyError, httpx.HTTPError, TimeoutError) as exc:
            raise HTTPException(502, "本地已锁定，网关急停未确认，请立即现场核查") from exc

    @app.get("/api/v1/system/capabilities")
    async def capabilities() -> dict[str, Any]:
        return dict(
            emergency_purge=dict(armed=purge.armed, status="reserved"),
            hardware_estop=True,
            sse=True,
        )

    @app.post(root + "/emergency-purge")
    async def reserved(rack_id: str) -> JSONResponse:
        check(rack_id)
        try:
            await purge.invoke(rack_id)
        except NotImplementedError as exc:
            return JSONResponse({"code": "NOT_ARMED", "detail": str(exc)}, status_code=501)
        return JSONResponse({})

    @app.get(single + "/timeline")
    async def timeline(
        rack_id: str, slot_id: str, limit: int = Query(40, ge=1, le=200)
    ) -> list[dict[str, Any]]:
        check(rack_id, slot_id)
        return await rt.store.timeline(rack_id, slot_id, limit)

    @app.get(single + "/telemetry-history")
    async def history(
        rack_id: str, slot_id: str, limit: int = Query(120, ge=1, le=500)
    ) -> list[dict[str, Any]]:
        check(rack_id, slot_id)
        return await rt.store.history(rack_id, slot_id, limit)

    @app.get(root + "/swimlane")
    async def swimlane(
        rack_id: str, seconds: int = Query(300, ge=1, le=3600)
    ) -> list[dict[str, Any]]:
        check(rack_id)
        return await rt.store.swimlane(rack_id, seconds)

    @app.get("/api/v1/ecosystem/status")
    async def ecosystem() -> dict[str, Any]:
        async def probe(url: str) -> dict[str, Any]:
            try:
                async with asyncio.timeout(0.6):
                    result = await rt.http.get(url, timeout=0.5)
                    online = result.status_code < 500
            except (TimeoutError, httpx.HTTPError):
                online = False
            return dict(url=url, online=online)

        cfg = rt.cfg.ecosystem
        evaluation, arena = await asyncio.gather(probe(cfg.eval_url), probe(cfg.arena_url))
        return dict(eval=evaluation, arena=arena)
