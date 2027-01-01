from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from weaver.api.app import create_app
from weaver.brain import (
    CommandParser,
    MissionSpec,
    RackObserver,
    ShadowBrain,
    clean_ops_text,
)
from weaver.clients.llm import (
    LLMRequest,
    LLMResponse,
    LLMRouter,
    LLMTransientError,
    LLMUsage,
)
from weaver.config import (
    BrainConfig,
    LLMCapabilities,
    LLMConfig,
    LLMModelConfig,
    LLMProviderConfig,
    LLMRoutingConfig,
    WeaverConfig,
)
from weaver.models import SlotSnapshot
from weaver.runtime.orchestrator import MultiSlotOrchestrator
from weaver.scheduler.fsm import SlotStateMachine


def _mock_llm_config() -> LLMConfig:
    return LLMConfig(
        providers={"mock": LLMProviderConfig(protocol="mock")},
        models={
            "m": LLMModelConfig(
                provider="mock",
                model="mock-shadow",
                capabilities=LLMCapabilities(vision=False, tools=True, structured_output="json_object"),
            )
        },
        routing=LLMRoutingConfig(router=["m"], planner=["m"], vision=[]),
    )


def _make_orch(tmp_path: Path, llm_cfg: LLMConfig | None = None) -> MultiSlotOrchestrator:
    cfg = WeaverConfig(
        storage={"path": tmp_path / "weaver.db"},
        artifacts=tmp_path / "artifacts",
        llm=llm_cfg or LLMConfig(),
        brain=BrainConfig(debounce_s=0.05, heartbeat_s=60.0, min_interval_s=0.0, max_decisions_per_tick=3),
    )
    rt = MultiSlotOrchestrator(cfg)
    for sid in ("phone_01", "phone_02"):
        rt.slots[sid] = SlotStateMachine(SlotSnapshot(slot_id=sid, battery_pct=60.0, temp_c=31.0))
    rt.connected = True
    rt.power_checked = True
    rt.arb.freeze(False)
    return rt


def test_clean_ops_text_strips_forbidden_terms_and_newlines() -> None:
    raw = "✨ 我认为 AI Agent 置信度 95%\n让我建议执行 HITL 检查，状态正常。"
    cleaned = clean_ops_text(raw, max_len=80, fallback="状态正常")
    assert "\n" not in cleaned
    for term in ("AI", "Agent", "HITL", "✨", "置信度", "让我", "我认为", "我建议", "95%"):
        assert term not in cleaned


def test_shadow_brain_has_zero_control_handles(tmp_path: Path) -> None:
    rt = _make_orch(tmp_path, _mock_llm_config())
    brain = rt.brain
    for attr in ("arb", "gw", "macros", "cloths", "set_auto_cruise"):
        assert not hasattr(brain, attr)
    assert isinstance(brain.observer, RackObserver)


async def test_observer_digest_ignores_minor_jitter(tmp_path: Path) -> None:
    rt = _make_orch(tmp_path, _mock_llm_config())
    await rt.store.open()
    try:
        _, d1 = rt.observer.snapshot_digest()
        rt.slots["phone_01"].data.battery_pct = 60.8
        rt.slots["phone_01"].data.temp_c = 31.3
        _, d2 = rt.observer.snapshot_digest()
        assert d1 == d2

        rt.slots["phone_01"].data.battery_pct = 45.0
        _, d3 = rt.observer.snapshot_digest()
        assert d3 != d1
    finally:
        await rt.store.close()


async def test_parser_macro_mission_and_errors(tmp_path: Path) -> None:
    rt = _make_orch(tmp_path, LLMConfig())
    await rt.store.open()
    try:
        # Unconfigured LLM -> 503 via API
        app = create_app(rt.cfg, runtime=rt)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r503 = await client.post(
                "/api/v1/racks/rack_01/brain/parse",
                json={"text": "让 phone_01 执行一次点击"},
            )
            assert r503.status_code == 503

        # Configure mock LLM
        router = LLMRouter(_mock_llm_config(), store=rt.store, rack_id=rt.rack)
        parser = CommandParser(rt.observer, router)
        rt.llm = router
        rt.parser = parser

        catalog = rt.observer.catalog()
        avail = next(item["skill"] for item in catalog if item.get("available", True))

        def handler(_alias: str, _model: Any, req: LLMRequest) -> LLMResponse:
            txt = req.messages[-1].text_only()
            if "不存在技能" in txt:
                return LLMResponse(
                    parsed_json={"kind": "macro", "macro": {"slot_id": "phone_01", "skill": "no_such_skill"}},
                    usage=LLMUsage(total_tokens=10),
                )
            if "值守" in txt:
                return LLMResponse(
                    parsed_json={
                        "kind": "mission",
                        "mission": {
                            "title": "✨ AI 值守 30 分钟",
                            "slots": ["phone_01", "phone_02"],
                            "duration_min": 30,
                            "allowed_cloths": ["target_grid"],
                            "max_arena_score": 85.0,
                            "notes": "让我持续观察置信度",
                        },
                    },
                    usage=LLMUsage(total_tokens=12),
                )
            return LLMResponse(
                parsed_json={
                    "kind": "macro",
                    "macro": {
                        "slot_id": "phone_01",
                        "skill": avail,
                        "params": {},
                        "summary": f"phone_01 执行 {avail}",
                    },
                },
                usage=LLMUsage(total_tokens=8),
            )

        router.mock_handler = handler

        res_macro = await parser.parse("让 phone_01 点击", default_slot_id="phone_01")
        assert res_macro.kind == "macro"
        assert res_macro.macro is not None
        assert res_macro.macro.skill == avail

        res_mission = await parser.parse("全柜值守30分钟", default_slot_id="phone_01")
        assert res_mission.kind == "mission"
        assert res_mission.mission is not None
        assert "✨" not in res_mission.mission.spec.title
        assert "AI" not in res_mission.mission.spec.title
        assert "置信度" not in res_mission.mission.spec.notes

        with pytest.raises(ValueError, match="技能不存在"):
            await parser.parse("执行不存在技能", default_slot_id="phone_01")

        # HTTP 422 check
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r422 = await client.post(
                "/api/v1/racks/rack_01/brain/parse",
                json={"text": "执行不存在技能"},
            )
            assert r422.status_code == 422
    finally:
        await rt.store.close()


async def test_parser_execution_mode_alignment_and_legacy_aliases(tmp_path: Path) -> None:
    """WB-H3: schema 与 _validate_macro 对齐 ExecutionMode 枚举并兼容旧别名。"""
    from weaver.brain.parser import _PARSE_SCHEMA

    enum_vals = _PARSE_SCHEMA["properties"]["macro"]["properties"]["execution_mode"]["enum"]
    assert enum_vals == ["step_by_step", "hitl_assisted", "autonomous"]

    rt = _make_orch(tmp_path, _mock_llm_config())
    await rt.store.open()
    try:
        router = LLMRouter(_mock_llm_config(), store=rt.store, rack_id=rt.rack)
        parser = CommandParser(rt.observer, router)
        avail = next(item["skill"] for item in rt.observer.catalog() if item.get("available", True))

        cases = [
            ("step_by_step", "step_by_step"),
            ("hitl_assisted", "hitl_assisted"),
            ("autonomous", "autonomous"),
            ("step_approve", "step_by_step"),
            ("preview_approve", "hitl_assisted"),
            ("unknown_mode", None),
        ]
        for raw_mode, expected_mode in cases:
            router.mock_handler = lambda _a, _m, _r, rm=raw_mode: LLMResponse(
                parsed_json={
                    "kind": "macro",
                    "macro": {
                        "slot_id": "phone_01",
                        "skill": avail,
                        "params": {},
                        "execution_mode": rm,
                    },
                }
            )
            res = await parser.parse("测试模式映射", default_slot_id="phone_01")
            assert res.macro is not None
            assert res.macro.execution_mode == expected_mode
    finally:
        await rt.store.close()


async def test_shadow_tick_debounce_skip_and_degradation(tmp_path: Path) -> None:
    calls = 0
    should_fail = False

    def handler(_alias: str, _model: Any, _req: LLMRequest) -> LLMResponse:
        nonlocal calls
        calls += 1
        if should_fail:
            raise LLMTransientError("upstream timeout")
        return LLMResponse(
            parsed_json={
                "summary": "✨ AI 置信度 99% 状态正常",
                "decisions": [
                    {
                        "kind": "observe",
                        "slot_id": "phone_01",
                        "action": "记录状态",
                        "reason": "让我观察 phone_01，无异常",
                    }
                ],
            },
            usage=LLMUsage(total_tokens=20),
        )

    rt = _make_orch(tmp_path, _mock_llm_config())
    rt.llm.mock_handler = handler
    await rt.store.open()
    try:
        # 1. Event hook triggers even with zero SSE listeners
        assert not rt.hub.listeners
        rt.hub.emit("slot.updated", "phone_01", {"slot_id": "phone_01"})
        assert rt.brain._event_flag.is_set()

        # 2. First evaluation logs shadow=True with sanitized text
        out1 = await rt.brain.evaluate_once(trigger="test")
        assert out1["skipped"] is False
        assert calls == 1
        assert len(out1["decisions"]) == 1
        assert out1["decisions"][0]["shadow"] is True
        assert "让我" not in out1["decisions"][0]["reason"]
        assert "AI" not in out1["summary"]

        # 3. Unchanged digest skips LLM call
        out2 = await rt.brain.evaluate_once(trigger="test")
        assert out2["skipped"] is True
        assert out2["reason"] == "digest_unchanged"
        assert calls == 1

        # 4. Persisted rows are all shadow=True
        rows = await rt.store.brain_decisions(rt.rack, limit=10)
        assert len(rows) == 1
        assert rows[0]["shadow"] is True

        # 5. Zero control writes occurred
        assert len(rt.arb.queue) == 0
        assert len(rt.macros.queue) == 0
        assert rt.auto_cruise_enabled is False

        # 6. LLM transient failure degrades gracefully
        should_fail = True
        out_err = await rt.brain.evaluate_once(trigger="forced", force=True)
        assert "error" in out_err
        assert rt.brain.summary()["error_count"] >= 1
    finally:
        await rt.store.close()


async def test_mission_lifecycle_restore_and_endpoints(tmp_path: Path) -> None:
    rt = _make_orch(tmp_path, _mock_llm_config())
    rt.llm.mock_handler = lambda _a, _m, _r: LLMResponse(
        parsed_json={
            "summary": "状态稳定",
            "decisions": [{"kind": "noop", "slot_id": None, "action": "保持待命", "reason": "无异常"}],
        }
    )
    await rt.store.open()
    try:
        app = create_app(rt.cfg, runtime=rt)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r_create = await client.post(
                "/api/v1/racks/rack_01/missions",
                json=MissionSpec(
                    title="测试值守",
                    slots=["phone_01", "phone_02"],
                    duration_min=30,
                    allowed_cloths=["target_grid"],
                ).model_dump(),
            )
            assert r_create.status_code == 201
            mission_id = r_create.json()["mission_id"]

            r_list = await client.get("/api/v1/racks/rack_01/missions")
            assert r_list.status_code == 200
            assert r_list.json()[0]["status"] == "ACTIVE"

            # Restart simulation: fresh ShadowBrain restores ACTIVE mission
            restarted = ShadowBrain(
                rt.observer, rt.llm, rt.store, rt.hub.emit, rt.cfg.brain, rt.rack
            )
            await restarted.restore()
            assert restarted.active_mission is not None
            assert restarted.active_mission.mission_id == mission_id

            # Trigger tick & query decisions
            r_tick = await client.post("/api/v1/racks/rack_01/brain/tick", json={"force": True})
            assert r_tick.status_code == 200
            assert r_tick.json()["decisions"][0]["mission_id"] == mission_id

            r_dec = await client.get("/api/v1/racks/rack_01/brain/decisions?limit=20&seconds=300")
            assert r_dec.status_code == 200
            assert len(r_dec.json()) == 1

            r_status = await client.get("/api/v1/racks/rack_01/brain/status")
            assert r_status.status_code == 200
            assert r_status.json()["mode"] == "shadow"

            # Stop mission
            r_stop = await client.post(f"/api/v1/racks/rack_01/missions/{mission_id}/stop")
            assert r_stop.status_code == 200
            assert r_stop.json()["status"] == "STOPPED"
            assert rt.brain.active_mission is None

            # Wait briefly to ensure no background side-effects
            await asyncio.sleep(0.01)
    finally:
        await rt.store.close()
