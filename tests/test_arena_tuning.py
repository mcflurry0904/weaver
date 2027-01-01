from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
from aiohttp import web
from aiohttp.test_utils import TestServer

from weaver.api.app import create_app
from weaver.brain.tuner import clamp_scheduler_patch
from weaver.clients.gateway import GatewayClient
from weaver.config import (
    LLMCapabilities,
    LLMConfig,
    LLMModelConfig,
    LLMProviderConfig,
    LLMRoutingConfig,
    SchedulerConfig,
    WeaverConfig,
)
from weaver.models import Move, SlotSnapshot
from weaver.runtime.orchestrator import MultiSlotOrchestrator
from weaver.scheduler.fsm import SlotStateMachine


def test_clamp_scheduler_patch_enforces_hard_bounds_and_relations() -> None:
    base = SchedulerConfig(burst_min=4, burst_max=7, cooldown_ms=8000, cooldown_max_ms=16000)
    next_cfg, applied, notes = clamp_scheduler_patch(
        base,
        {
            "burst_min": 99,
            "burst_max": 2,
            "cooldown_ms": 99999,
            "cooldown_max_ms": 100,
            "intra_burst_min_ms": 900,
            "intra_burst_max_ms": 650,
            "motion_profile": "fast_human",
            "unknown_key": 123,
        },
    )
    assert next_cfg.burst_min == 8
    assert next_cfg.burst_max == 8
    assert next_cfg.cooldown_ms == 30000
    assert next_cfg.cooldown_max_ms == 30000
    assert next_cfg.intra_burst_min_ms == 900.0
    assert next_cfg.intra_burst_max_ms == 900.0
    assert next_cfg.motion_profile == "fast_human"
    assert "unknown_key" not in applied
    assert any("钳位" in n for n in notes)


def test_clamp_scheduler_patch_rejects_bad_motion_profile() -> None:
    base = SchedulerConfig()
    next_cfg, applied, notes = clamp_scheduler_patch(base, {"motion_profile": "../bad"})
    assert next_cfg.motion_profile is None
    assert "motion_profile" not in applied
    assert any("motion_profile" in n for n in notes)


async def test_gateway_action_passes_options_profile() -> None:
    captured: list[dict[str, Any]] = []

    async def handler(req: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(req.content)
        captured.append(body)
        return httpx.Response(
            200,
            json={
                "trace_id": req.headers["X-Loom-Trace-Id"],
                "status": "completed",
                "dry_run": False,
                "execution": {"z_is_down": False, "final_gantry_mm": [10.0, 20.0]},
            },
        )

    from weaver.models import Options

    cfg = WeaverConfig(scheduler=SchedulerConfig(motion_profile="tuned_v1"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        gw = GatewayClient(cfg, http)
        await gw.action("tr_profile", Move(target_mm=(10.0, 20.0)), options=Options(profile="tuned_v1"))
    assert captured[0]["options"] == {"profile": "tuned_v1", "dry_run": False, "include_plan": False}


async def test_tuning_unconfigured_arena_returns_503(tmp_path: Path) -> None:
    cfg = WeaverConfig(storage={"path": tmp_path / "weaver.db"}, arena_url=None)
    rt = MultiSlotOrchestrator(cfg)
    await rt.store.open()
    try:
        app = create_app(rt.cfg, runtime=rt)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.post("/api/v1/racks/rack_01/brain/tuning/run", json={"patch": {"burst_min": 5}})
            assert r.status_code == 503
    finally:
        await rt.store.close()


async def test_closed_loop_tuning_keep_auto_rollback_and_manual_rollback(tmp_path: Path) -> None:
    scores = {"cand_good": 22.5, "cand_bad": 68.0}
    verdicts = {"cand_good": "PASS", "cand_bad": "HIGH_RISK"}

    async def library(_req: web.Request) -> web.Response:
        return web.json_response({"default": "run_base"})

    async def report_json(req: web.Request) -> web.Response:
        cand = req.query["candidate"]
        return web.json_response(
            {
                "total_score": scores[cand],
                "verdict": verdicts[cand],
                "weights": {},
                "layers": {},
            }
        )

    app_arena = web.Application()
    app_arena.router.add_get("/api/v1/console/library", library)
    app_arena.router.add_get("/api/v1/console/report.json", report_json)

    async with TestServer(app_arena) as server:
        arena_url = str(server.make_url("/")).rstrip("/")
        cfg = WeaverConfig(
            storage={"path": tmp_path / "weaver.db"},
            arena_url=arena_url,
            scheduler=SchedulerConfig(burst_min=4, burst_max=7, motion_profile="base_v1"),
            llm=LLMConfig(
                providers={"mock": LLMProviderConfig(protocol="mock")},
                models={
                    "m": LLMModelConfig(
                        provider="mock",
                        model="mock-tuner",
                        capabilities=LLMCapabilities(vision=False, tools=True, structured_output="json_object"),
                    )
                },
                routing=LLMRoutingConfig(router=["m"], planner=["m"], vision=[]),
            ),
        )
        rt = MultiSlotOrchestrator(cfg)
        rt.slots["phone_01"] = SlotStateMachine(SlotSnapshot(slot_id="phone_01"))
        await rt.store.open()
        try:
            app = create_app(rt.cfg, runtime=rt)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                # 1. Improvement -> KEPT and hot-applied
                r_good = await client.post(
                    "/api/v1/racks/rack_01/brain/tuning/run",
                    json={
                        "patch": {"burst_min": 3, "burst_max": 6, "motion_profile": "cand_v2"},
                        "baseline_run_id": "run_base",
                        "baseline_score": 40.0,
                        "candidate_run_id": "cand_good",
                    },
                )
                assert r_good.status_code == 200
                good = r_good.json()
                assert good["status"] == "KEPT"
                assert good["delta_score"] == -17.5
                assert rt.cfg.scheduler.burst_min == 3
                assert rt.cfg.scheduler.motion_profile == "cand_v2"

                # 2. Regression -> automatic ROLLED_BACK
                r_bad = await client.post(
                    "/api/v1/racks/rack_01/brain/tuning/run",
                    json={
                        "patch": {"burst_min": 6, "burst_max": 10},
                        "baseline_run_id": "run_base",
                        "baseline_score": 22.5,
                        "candidate_run_id": "cand_bad",
                    },
                )
                assert r_bad.status_code == 200
                bad = r_bad.json()
                assert bad["status"] == "ROLLED_BACK"
                assert rt.cfg.scheduler.burst_min == 3  # restored to pre-bad state

                # 3. Manual rollback of kept experiment restores original base_v1
                r_rb = await client.post(
                    f"/api/v1/racks/rack_01/brain/tuning/experiments/{good['exp_id']}/rollback"
                )
                assert r_rb.status_code == 200
                assert r_rb.json()["status"] == "ROLLED_BACK"
                assert rt.cfg.scheduler.burst_min == 4
                assert rt.cfg.scheduler.motion_profile == "base_v1"

                # 4. Persisted experiments list
                exps = (await client.get("/api/v1/racks/rack_01/brain/tuning/experiments")).json()
                assert len(exps) == 2
        finally:
            await rt.store.close()


async def test_arena_client_full_contract_and_wait_job() -> None:
    import pytest

    from weaver.clients.arena import ArenaClient

    polls = 0
    mode = "ok"

    async def handler(req: httpx.Request) -> httpx.Response:
        nonlocal polls
        path = req.url.path
        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if path == "/api/v1/console/library":
            return httpx.Response(200, json={"default": "run_base"})
        if path == "/api/v1/console/jobs" and req.method == "POST":
            return httpx.Response(202, json={"id": "job_1", "phase": "preparing", "busy": True})
        if path == "/api/v1/console/jobs" and req.method == "GET":
            polls += 1
            if mode == "fail":
                return httpx.Response(
                    200, json={"id": "job_1", "phase": "failed", "busy": False, "error": "boom"}
                )
            if mode == "timeout":
                return httpx.Response(
                    200, json={"id": "job_1", "phase": "running", "busy": True}
                )
            if polls < 2:
                return httpx.Response(
                    200, json={"id": "job_1", "phase": "running", "busy": True}
                )
            return httpx.Response(
                200, json={"id": "job_1", "phase": "done", "busy": False, "candidate": "cand_1"}
            )
        if path == "/api/v1/console/jobs/job_1/stop":
            return httpx.Response(200, json={})
        if path == "/api/v1/console/report.json":
            return httpx.Response(200, json={"total_score": 18.0, "verdict": "PASS"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = ArenaClient("http://arena.test", http)
        assert (await client.health())["status"] == "ok"
        assert (await client.library())["default"] == "run_base"
        job = await client.start_capture(
            baseline="run_base", duration_s=10, weaver_port=8790, name="cap"
        )
        assert job["id"] == "job_1"
        done = await client.wait_job("job_1", timeout_s=5.0, poll_s=0.01)
        assert done["candidate"] == "cand_1"
        await client.stop_job("job_1")
        rep = await client.report_json("cand_1", "run_base")
        assert rep["total_score"] == 18.0

        mode = "fail"
        with pytest.raises(RuntimeError, match="boom"):
            await client.wait_job("job_1", timeout_s=1.0, poll_s=0.01)

        mode = "timeout"
        with pytest.raises(TimeoutError):
            await client.wait_job("job_1", timeout_s=0.03, poll_s=0.01)


async def test_autopilot_recommend_tune_and_cooldown(tmp_path: Path) -> None:
    from weaver.clients.llm import LLMResponse

    polls = 0

    async def library(_req: web.Request) -> web.Response:
        return web.json_response({"default": "run_base"})

    async def start_job(_req: web.Request) -> web.Response:
        return web.json_response({"id": "job_tune", "phase": "preparing", "busy": True}, status=202)

    async def get_job(_req: web.Request) -> web.Response:
        nonlocal polls
        polls += 1
        if polls == 1:
            return web.json_response({"id": "job_tune", "phase": "running", "busy": True})
        return web.json_response(
            {"id": "job_tune", "phase": "done", "busy": False, "candidate": "cand_auto"}
        )

    async def report_json(_req: web.Request) -> web.Response:
        return web.json_response(
            {"total_score": 25.0, "verdict": "PASS", "weights": {}, "layers": {}}
        )

    app_arena = web.Application()
    app_arena.router.add_get("/api/v1/console/library", library)
    app_arena.router.add_post("/api/v1/console/jobs", start_job)
    app_arena.router.add_get("/api/v1/console/jobs", get_job)
    app_arena.router.add_get("/api/v1/console/report.json", report_json)

    async with TestServer(app_arena) as server:
        arena_url = str(server.make_url("/")).rstrip("/")
        cfg = WeaverConfig(
            storage={"path": tmp_path / "weaver.db"},
            arena_url=arena_url,
            llm=LLMConfig(
                providers={"mock": LLMProviderConfig(protocol="mock")},
                models={
                    "m": LLMModelConfig(
                        provider="mock",
                        model="mock-tuner",
                        capabilities=LLMCapabilities(
                            vision=False, tools=True, structured_output="json_object"
                        ),
                    )
                },
                routing=LLMRoutingConfig(router=["m"], planner=["m"], vision=[]),
            ),
        )
        rt = MultiSlotOrchestrator(cfg)
        rt.slots["phone_01"] = SlotStateMachine(SlotSnapshot(slot_id="phone_01"))
        rt.connected = True
        rt.power_checked = True
        rt.arb.freeze(False)
        rt.set_run_mode("autopilot")
        rt.llm.mock_handler = lambda _a, _m, _r: LLMResponse(
            parsed_json={
                "summary": "风险分偏高，触发闭环调优",
                "decisions": [
                    {
                        "kind": "recommend_tune",
                        "slot_id": None,
                        "action": "执行参数调优",
                        "reason": "risk score high",
                        "params": {"patch": {"burst_min": 3, "burst_max": 5}, "baseline_score": 45.0, "duration_s": 5},
                    }
                ],
            }
        )
        await rt.store.open()
        try:
            # Override poll_s via apply_direct & run_experiment
            direct = await rt.tuner.apply_direct({"burst_min": 5, "burst_max": 8}, rationale="手动微调")
            assert direct["status"] == "APPLIED"
            assert rt.cfg.scheduler.burst_min == 5

            out1 = await rt.brain.evaluate_once(trigger="tune1", force=True)
            assert out1["actions_taken"] == 1
            assert out1["decisions"][0]["shadow"] is False
            assert out1["decisions"][0]["data"]["tune_status"] == "KEPT"

            # Second tick inside cooldown must skip
            out2 = await rt.brain.evaluate_once(trigger="tune2", force=True)
            assert out2["actions_taken"] == 0
            assert out2["decisions"][0]["data"]["skipped_reason"] == "tune_cooldown"
        finally:
            await rt.store.close()
