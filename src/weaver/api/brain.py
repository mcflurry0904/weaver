from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException, Query
from pydantic import Field

from ..brain.models import MissionSpec
from ..clients.camera import now_ms
from ..clients.llm import LLMError, LLMNotConfiguredError
from ..models import Contract
from ..runtime.orchestrator import MultiSlotOrchestrator


class ParseRequest(Contract):
    text: str = Field(min_length=1, max_length=400)
    default_slot_id: str | None = None


class TickRequest(Contract):
    force: bool = False
    trigger: str = "manual"


def brain_routes(app: FastAPI, rt: MultiSlotOrchestrator) -> None:
    root = "/api/v1/racks/{rack_id}"

    def check(rack_id: str) -> None:
        if rack_id != rt.rack:
            raise HTTPException(404, "未知机柜")

    @app.get(root + "/brain/status")
    async def brain_status(rack_id: str) -> dict[str, Any]:
        check(rack_id)
        return rt.brain.status()

    @app.post(root + "/brain/parse")
    async def brain_parse(rack_id: str, body: ParseRequest) -> dict[str, Any]:
        check(rack_id)
        try:
            result = await rt.parser.parse(body.text, default_slot_id=body.default_slot_id)
            return result.model_dump(mode="json")
        except LLMNotConfiguredError as exc:
            raise HTTPException(503, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except LLMError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.post(root + "/brain/tick")
    async def brain_tick(rack_id: str, body: TickRequest | None = None) -> dict[str, Any]:
        check(rack_id)
        req = body or TickRequest()
        return await rt.brain.evaluate_once(trigger=req.trigger, force=req.force)

    @app.get(root + "/brain/decisions")
    async def brain_decisions(
        rack_id: str,
        limit: int = Query(100, ge=1, le=500),
        seconds: int | None = Query(None, ge=1, le=86400),
    ) -> list[dict[str, Any]]:
        check(rack_id)
        since_ms = now_ms() - seconds * 1000 if seconds is not None else None
        return await rt.store.brain_decisions(rack_id, limit=limit, since_ms=since_ms)

    @app.get(root + "/missions")
    async def list_missions(
        rack_id: str, limit: int = Query(20, ge=1, le=100)
    ) -> list[dict[str, Any]]:
        check(rack_id)
        return await rt.store.missions(rack_id, limit=limit)

    @app.post(root + "/missions", status_code=201)
    async def create_mission(rack_id: str, body: MissionSpec) -> dict[str, Any]:
        check(rack_id)
        try:
            mission = await rt.brain.start_mission(body)
            return mission.model_dump(mode="json")
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post(root + "/missions/{mission_id}/stop")
    async def stop_mission(rack_id: str, mission_id: str) -> dict[str, Any]:
        check(rack_id)
        try:
            mission = await rt.brain.stop_mission(mission_id)
            return mission.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
