from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException, Query
from pydantic import Field

from ..brain.models import MissionSpec
from ..clients.camera import now_ms
from ..clients.llm import LLMError, LLMNotConfiguredError
from ..macros.engine import Conflict
from ..models import Contract
from ..runtime.orchestrator import MultiSlotOrchestrator


class ParseRequest(Contract):
    text: str = Field(min_length=1, max_length=400)
    default_slot_id: str | None = None


class TickRequest(Contract):
    force: bool = False
    trigger: str = "manual"


class TuningApplyRequest(Contract):
    patch: dict[str, Any] = Field(default_factory=dict)
    rationale: str = "手动热调优"


class TuningRunRequest(Contract):
    patch: dict[str, Any] | None = None
    baseline_run_id: str | None = None
    baseline_score: float | None = None
    candidate_run_id: str | None = None
    duration_s: int = Field(default=20, ge=1, le=600)
    max_arena_score: float | None = Field(default=None, ge=0.0, le=100.0)
    rationale: str = ""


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

    @app.get(root + "/brain/proposals")
    async def list_proposals(
        rack_id: str,
        status: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ) -> list[dict[str, Any]]:
        check(rack_id)
        return await rt.store.proposals(rack_id, status=status, limit=limit)

    @app.post(root + "/brain/proposals/{proposal_id}/approve")
    async def approve_proposal(rack_id: str, proposal_id: str) -> dict[str, Any]:
        check(rack_id)
        try:
            return await rt.brain.approve_proposal(proposal_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post(root + "/brain/proposals/{proposal_id}/reject")
    async def reject_proposal(rack_id: str, proposal_id: str) -> dict[str, Any]:
        check(rack_id)
        try:
            return await rt.brain.reject_proposal(proposal_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post(root + "/brain/slots/{slot_id}/inspect")
    async def inspect_slot(rack_id: str, slot_id: str) -> dict[str, Any]:
        check(rack_id)
        if slot_id not in rt.slots:
            raise HTTPException(404, "未知机位")
        try:
            res = await rt.executor.inspect_slot(slot_id, rt.llm)
            return res.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except LLMNotConfiguredError as exc:
            raise HTTPException(503, str(exc)) from exc
        except LLMError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.post(root + "/brain/macros/{run_id}/review")
    async def review_macro(rack_id: str, run_id: str) -> dict[str, Any]:
        check(rack_id)
        try:
            res = await rt.executor.review_macro_step(run_id, rt.llm)
            return res.model_dump(mode="json")
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except LLMNotConfiguredError as exc:
            raise HTTPException(503, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except LLMError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.get(root + "/brain/tuning/status")
    async def tuning_status(rack_id: str) -> dict[str, Any]:
        check(rack_id)
        return rt.tuner.status()

    @app.get(root + "/brain/tuning/experiments")
    async def tuning_experiments(
        rack_id: str, limit: int = Query(30, ge=1, le=100)
    ) -> list[dict[str, Any]]:
        check(rack_id)
        return await rt.store.tuning_experiments(rack_id, limit=limit)

    @app.post(root + "/brain/tuning/apply")
    async def tuning_apply(rack_id: str, body: TuningApplyRequest) -> dict[str, Any]:
        check(rack_id)
        try:
            return await rt.tuner.apply_direct(body.patch, rationale=body.rationale)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post(root + "/brain/tuning/run")
    async def tuning_run(rack_id: str, body: TuningRunRequest | None = None) -> dict[str, Any]:
        check(rack_id)
        req = body or TuningRunRequest()
        try:
            return await rt.tuner.run_experiment(
                patch=req.patch,
                baseline_run_id=req.baseline_run_id,
                baseline_score=req.baseline_score,
                candidate_run_id=req.candidate_run_id,
                duration_s=req.duration_s,
                max_arena_score=req.max_arena_score,
                rationale=req.rationale,
            )
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except LLMError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.post(root + "/brain/tuning/experiments/{exp_id}/rollback")
    async def tuning_rollback(rack_id: str, exp_id: str) -> dict[str, Any]:
        check(rack_id)
        try:
            return await rt.tuner.rollback(exp_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
