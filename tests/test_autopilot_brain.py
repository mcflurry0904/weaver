from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from weaver.api.app import create_app
from weaver.brain.models import MissionSpec
from weaver.clients.llm import LLMRequest, LLMResponse, LLMUsage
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


def _llm_cfg(*, vision: bool = True) -> LLMConfig:
    return LLMConfig(
        providers={"mock": LLMProviderConfig(protocol="mock")},
        models={
            "m": LLMModelConfig(
                provider="mock",
                model="mock-autopilot",
                capabilities=LLMCapabilities(
                    vision=vision, tools=True, structured_output="json_object"
                ),
            )
        },
        routing=LLMRoutingConfig(
            router=["m"],
            planner=["m"],
            vision=["m"] if vision else [],
        ),
    )


def _make_rt(tmp_path: Path, llm_cfg: LLMConfig | None = None) -> MultiSlotOrchestrator:
    cfg = WeaverConfig(
        storage={"path": tmp_path / "weaver.db"},
        artifacts=tmp_path / "artifacts",
        llm=llm_cfg or LLMConfig(),
        brain=BrainConfig(
            debounce_s=0.05,
            heartbeat_s=60.0,
            min_interval_s=0.0,
            max_decisions_per_tick=3,
            max_actions_per_tick=2,
            human_yield_s=60.0,
        ),
    )
    rt = MultiSlotOrchestrator(cfg)
    for sid in ("phone_01", "phone_02"):
        rt.slots[sid] = SlotStateMachine(
            SlotSnapshot(slot_id=sid, battery_pct=60.0, temp_c=31.0, cartridge_id="target_grid")
        )
    rt.connected = True
    rt.power_checked = True
    rt.arb.freeze(False)
    return rt


async def test_autopilot_mode_gating_and_estop_fallback(tmp_path: Path) -> None:
    # Unconfigured LLM cannot enter autopilot
    rt_no_llm = _make_rt(tmp_path / "no_llm", LLMConfig())
    await rt_no_llm.store.open()
    try:
        app = create_app(rt_no_llm.cfg, runtime=rt_no_llm)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.post("/api/v1/racks/rack_01/mode", json={"mode": "autopilot"})
            assert r.status_code == 409
    finally:
        await rt_no_llm.store.close()

    # Configured + ready enters autopilot; estop forces back to standby
    rt = _make_rt(tmp_path / "ok", _llm_cfg())
    await rt.store.open()
    try:
        app = create_app(rt.cfg, runtime=rt)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r_ok = await client.post("/api/v1/racks/rack_01/mode", json={"mode": "autopilot"})
            assert r_ok.status_code == 200
            assert r_ok.json()["run_mode"] == "autopilot"
            assert rt.auto_cruise_enabled is False
            assert rt.standby is False

            # Simulate alarm dropping autopilot back to standby
            from weaver.clients.gateway import Alarm

            rt.alarm(Alarm("TEST_ALARM", "tr_test", "simulated"))
            assert rt.run_mode == "standby"
    finally:
        await rt.store.close()


async def test_autopilot_tier1_executes_and_respects_human_yield(tmp_path: Path) -> None:
    rt = _make_rt(tmp_path, _llm_cfg())
    rt.set_run_mode("autopilot")

    def handler(_alias: str, _model: Any, _req: LLMRequest) -> LLMResponse:
        return LLMResponse(
            parsed_json={
                "summary": "暂停低电异常机位",
                "decisions": [
                    {
                        "kind": "recommend_pause",
                        "slot_id": "phone_01",
                        "action": "暂停 phone_01",
                        "reason": "模拟观察异常",
                    },
                    {
                        "kind": "recommend_pause",
                        "slot_id": "phone_02",
                        "action": "暂停 phone_02",
                        "reason": "模拟观察异常",
                    },
                ],
            },
            usage=LLMUsage(total_tokens=20),
        )

    rt.llm.mock_handler = handler
    await rt.store.open()
    try:
        # Human touches phone_01 -> autopilot must yield phone_01, still pause phone_02
        rt.brain.mark_human_activity("phone_01", "operator")
        assert rt.brain.is_yielded("phone_01") is True
        assert rt.brain.is_yielded("phone_02") is False

        out = await rt.brain.evaluate_once(trigger="test", force=True)
        assert out["mode"] == "autopilot"
        assert rt.slots["phone_01"].data.paused is False
        assert rt.slots["phone_02"].data.paused is True

        decs = out["decisions"]
        d1 = next(d for d in decs if d["slot_id"] == "phone_01")
        d2 = next(d for d in decs if d["slot_id"] == "phone_02")
        assert d1["shadow"] is True
        assert d1["data"]["skipped_reason"] == "human_preempted"
        assert d2["shadow"] is False
        assert d2["data"]["executed"] is True
    finally:
        await rt.store.close()


async def test_autopilot_tier2_proposal_approve_and_reject(tmp_path: Path) -> None:
    rt = _make_rt(tmp_path, _llm_cfg())
    rt.set_run_mode("autopilot")
    rt.slots["phone_02"].data.paused = True
    await rt.store.open()
    try:
        mission = await rt.brain.start_mission(
            MissionSpec(title="值守测试", slots=["phone_01", "phone_02"], duration_min=30)
        )

        def handler(_alias: str, _model: Any, _req: LLMRequest) -> LLMResponse:
            return LLMResponse(
                parsed_json={
                    "summary": "生成两项待审提案",
                    "decisions": [
                        {
                            "kind": "propose_resume_slot",
                            "slot_id": "phone_02",
                            "action": "恢复 phone_02",
                            "reason": "现场已稳定",
                        },
                        {
                            "kind": "propose_stop_mission",
                            "slot_id": None,
                            "action": "停止当前任务",
                            "reason": "测试提案驳回",
                        },
                    ],
                }
            )

        rt.llm.mock_handler = handler
        await rt.brain.evaluate_once(trigger="test", force=True)

        app = create_app(rt.cfg, runtime=rt)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            props = (await client.get("/api/v1/racks/rack_01/brain/proposals?status=PENDING")).json()
            assert len(props) == 2
            p_resume = next(p for p in props if p["kind"] == "resume_slot")
            p_stop = next(p for p in props if p["kind"] == "stop_mission")

            # Must NOT have executed automatically
            assert rt.slots["phone_02"].data.paused is True
            assert rt.brain.active_mission is not None

            # Approve resume_slot
            r_app = await client.post(
                f"/api/v1/racks/rack_01/brain/proposals/{p_resume['proposal_id']}/approve"
            )
            assert r_app.status_code == 200
            assert r_app.json()["status"] == "APPROVED"
            assert rt.slots["phone_02"].data.paused is False

            # Reject stop_mission -> mission stays ACTIVE
            r_rej = await client.post(
                f"/api/v1/racks/rack_01/brain/proposals/{p_stop['proposal_id']}/reject"
            )
            assert r_rej.status_code == 200
            assert r_rej.json()["status"] == "REJECTED"
            assert rt.brain.active_mission is not None
            assert rt.brain.active_mission.mission_id == mission.mission_id
    finally:
        await rt.store.close()


async def test_inspect_slot_readonly_and_vision_fallback(tmp_path: Path) -> None:
    rt = _make_rt(tmp_path, _llm_cfg(vision=False))
    await rt.store.open()
    try:
        app = create_app(rt.cfg, runtime=rt)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.post("/api/v1/racks/rack_01/brain/slots/phone_01/inspect")
            assert r.status_code == 200
            body = r.json()
            assert body["slot_id"] == "phone_01"
            assert body["vision_used"] is False
            assert len(rt.arb.queue) == 0
            assert len(rt.macros.queue) == 0
    finally:
        await rt.store.close()


async def test_vlm_review_is_advisory_only(tmp_path: Path) -> None:
    rt = _make_rt(tmp_path, _llm_cfg(vision=True))
    await rt.store.open()
    try:
        from weaver.macros.models import MacroGoal

        run = await rt.macros.enqueue(
            rt.slots["phone_01"].data,
            MacroGoal(skill="target_burst", params={"count": 1}),
            "step_by_step",
        )
        run.transition("AWAITING_APPROVAL")
        trace = "tr_" + "a" * 24
        run.current.trace_id = trace
        run.current.overlay_url = f"/api/v1/traces/{trace}/artifacts/1-overlay.png"
        img_dir = rt.cfg.artifacts / trace
        img_dir.mkdir(parents=True, exist_ok=True)
        # Minimal valid 1x1 PNG
        png_bytes = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
            b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        (img_dir / "1-overlay.png").write_bytes(png_bytes)
        await rt.store.log(rt.rack, "phone_01", trace, "snapshot", file="1-overlay.png", stage="overlay")
        await rt.macros.save(run)

        rt.llm.mock_handler = lambda _a, _m, _r: LLMResponse(
            parsed_json={"verdict": "ok", "note": "目标居中，无遮挡"}
        )

        app = create_app(rt.cfg, runtime=rt)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.post(f"/api/v1/racks/rack_01/brain/macros/{run.run_id}/review")
            assert r.status_code == 200
            data = r.json()
            assert data["verdict"] == "ok"
            assert "目标居中" in data["note"]
            # Strictly advisory: macro must STILL be AWAITING_APPROVAL!
            assert rt.macros.get(run.run_id).status == "AWAITING_APPROVAL"
    finally:
        await rt.store.close()


@pytest.mark.parametrize("bad_kind", ["estop", "reset_breaker", "mount_cloth"])
async def test_tier1_executor_rejects_high_risk_kinds(tmp_path: Path, bad_kind: str) -> None:
    rt = _make_rt(tmp_path, _llm_cfg())
    await rt.store.open()
    try:
        from weaver.brain.models import ShadowDecisionItem

        item = ShadowDecisionItem.model_construct(
            kind=bad_kind, slot_id="phone_01", action="bad", reason="bad", params={}
        )
        ok, _note, _meta = await rt.executor.execute_tier1(item, None)
        assert ok is False
    finally:
        await rt.store.close()


async def test_inspect_then_decide_two_step_loop(tmp_path: Path) -> None:
    rt = _make_rt(tmp_path, _llm_cfg(vision=True))
    rt.set_run_mode("autopilot")
    turn = 0

    def handler(_alias: str, _model: Any, req: LLMRequest) -> LLMResponse:
        nonlocal turn
        if req.has_images():
            return LLMResponse(text="phone_01 画面正常，电量偏低")
        turn += 1
        if turn == 1:
            return LLMResponse(
                parsed_json={
                    "summary": "先检查 phone_01 画面",
                    "decisions": [
                        {
                            "kind": "inspect_slot",
                            "slot_id": "phone_01",
                            "action": "巡检 phone_01",
                            "reason": "核对画面状态",
                        }
                    ],
                }
            )
        return LLMResponse(
            parsed_json={
                "summary": "巡检后暂停 phone_01",
                "decisions": [
                    {
                        "kind": "recommend_pause",
                        "slot_id": "phone_01",
                        "action": "暂停 phone_01",
                        "reason": "巡检确认需暂停",
                    }
                ],
            }
        )

    rt.llm.mock_handler = handler
    await rt.store.open()
    try:
        out = await rt.brain.evaluate_once(trigger="two_step", force=True)
        assert out["inspect_rounds"] == 1
        assert turn == 2
        assert rt.slots["phone_01"].data.paused is True
        assert out["decisions"][0]["shadow"] is False
        assert out["decisions"][0]["data"]["inspect_observations"]
    finally:
        await rt.store.close()


async def test_executor_tier1_macro_charge_recalibrate_and_bounds(tmp_path: Path) -> None:
    rt = _make_rt(tmp_path, _llm_cfg(vision=True))
    await rt.store.open()
    try:
        from weaver.brain.models import Mission, ShadowDecisionItem
        from weaver.clients.camera import now_ms

        ts = now_ms()
        mission = Mission(
            mission_id="ms_bound",
            rack_id=rt.rack,
            status="ACTIVE",
            created_ms=ts,
            updated_ms=ts,
            expires_ms=ts + 600_000,
            spec=MissionSpec(title="边界", slots=["phone_01"], duration_min=10),
        )
        # Out-of-bounds slot rejected
        ok, note, _ = await rt.executor.execute_tier1(
            ShadowDecisionItem(kind="recommend_pause", slot_id="phone_02", action="p", reason="r"),
            mission,
        )
        assert ok is False and "Mission" in note

        # Not ready rejected
        rt.connected = False
        ok, _, _ = await rt.executor.execute_tier1(
            ShadowDecisionItem(kind="recommend_pause", slot_id="phone_01", action="p", reason="r"),
            None,
        )
        assert ok is False
        rt.connected = True

        # recommend_macro missing skill & unavailable skill & success
        ok, _, _ = await rt.executor.execute_tier1(
            ShadowDecisionItem(kind="recommend_macro", slot_id="phone_01", action="m", reason="r"),
            mission,
        )
        assert ok is False
        ok, _, _ = await rt.executor.execute_tier1(
            ShadowDecisionItem(
                kind="recommend_macro",
                slot_id="phone_01",
                action="m",
                reason="r",
                params={"skill": "unknown_skill"},
            ),
            mission,
        )
        assert ok is False
        ok, _, meta = await rt.executor.execute_tier1(
            ShadowDecisionItem(
                kind="recommend_macro",
                slot_id="phone_01",
                action="m",
                reason="r",
                params={"skill": "target_burst", "params": {"count": 1}},
            ),
            mission,
        )
        assert ok is True and "run_id" in meta

        # recommend_recalibrate busy skip -> clear queue -> success
        ok, _, _ = await rt.executor.execute_tier1(
            ShadowDecisionItem(kind="recommend_recalibrate", slot_id="phone_01", action="rc", reason="r"),
            mission,
        )
        assert ok is False
        rt.macros.queue.clear()
        ok, _, meta2 = await rt.executor.execute_tier1(
            ShadowDecisionItem(kind="recommend_recalibrate", slot_id="phone_01", action="rc", reason="r"),
            mission,
        )
        assert ok is True and "run_id" in meta2

        # recommend_charge success & PowerControlError degradation
        async def fake_power(slot_id: str, mode: Any) -> dict[str, Any]:
            if slot_id == "phone_02":
                from weaver.runtime.orchestrator import PowerControlError

                raise PowerControlError(409, "温度过高")
            return {"slot_id": slot_id, "power_mode": mode.value}

        rt.set_slot_power_mode = fake_power  # type: ignore[method-assign]
        ok, _, pmeta = await rt.executor.execute_tier1(
            ShadowDecisionItem(
                kind="recommend_charge",
                slot_id="phone_01",
                action="c",
                reason="r",
                params={"power_mode": "auto"},
            ),
            None,
        )
        assert ok is True and pmeta["power_mode"] == "auto"
        ok, note, _ = await rt.executor.execute_tier1(
            ShadowDecisionItem(
                kind="recommend_charge", slot_id="phone_02", action="c", reason="r"
            ),
            None,
        )
        assert ok is False and "温度" in note
    finally:
        await rt.store.close()


async def test_executor_proposals_mount_unmount_stop_and_errors(tmp_path: Path, monkeypatch: Any) -> None:
    from types import SimpleNamespace

    from weaver.cloths import proxy
    from weaver.cloths.models import Cloth, ProviderRegistration

    rt = _make_rt(tmp_path, _llm_cfg(vision=True))
    await rt.store.open()
    try:
        # Unknown proposal kind
        with pytest.raises(ValueError):
            await rt.executor.execute_proposal({"kind": "nope", "slot_id": "phone_01", "data": {}})

        # stop_mission with no active mission
        with pytest.raises(ValueError):
            await rt.executor.execute_proposal({"kind": "stop_mission", "slot_id": None, "data": {}})

        # stop_mission active
        m = await rt.brain.start_mission(MissionSpec(title="t", slots=["phone_01"], duration_min=10))
        res_stop = await rt.executor.execute_proposal(
            {"kind": "stop_mission", "slot_id": None, "data": {"mission_id": m.mission_id}}
        )
        assert res_stop["status"] == "STOPPED"

        # resume_slot while switching fails
        rt.switching.add("phone_01")
        with pytest.raises(RuntimeError):
            await rt.executor.execute_proposal({"kind": "resume_slot", "slot_id": "phone_01", "data": {}})
        rt.switching.clear()

        # mount_cloth offline provider
        with pytest.raises(ValueError):
            await rt.executor.execute_proposal(
                {
                    "kind": "mount_cloth",
                    "slot_id": "phone_01",
                    "data": {"provider_id": "offline", "cloth_id": "demo"},
                }
            )

        # Register provider and mock proxy mount/unmount
        rt.cloths.register(
            ProviderRegistration(
                provider_id="mc_test",
                name="MC",
                base_url="http://127.0.0.1:9999",
                ttl_sec=30,
                slot_bindings=["phone_01"],
                cloths=[Cloth(cloth_id="demo", label="Demo", routes=["r1"], default_route="r1", skills=[])],
            )
        )

        async def fake_mount(provider: Any, slot_id: str, choice: Any) -> Any:
            return SimpleNamespace(
                slot_id=slot_id,
                cloth_id=choice.cloth_id,
                route=choice.route or "r1",
                seed=1,
                params={},
                backend="mock",
            )

        async def fake_unmount_ok(provider: Any, slot_id: str) -> bool:
            return True

        async def fake_unmount_fail(provider: Any, slot_id: str) -> bool:
            return False

        monkeypatch.setattr(proxy, "mount", fake_mount)
        monkeypatch.setattr(proxy, "unmount", fake_unmount_ok)

        res_m = await rt.executor.execute_proposal(
            {
                "kind": "mount_cloth",
                "slot_id": "phone_01",
                "data": {"provider_id": "mc_test", "cloth_id": "demo", "route": "r1"},
            }
        )
        assert res_m["cloth_id"] == "demo"
        assert rt.slots["phone_01"].data.target_kind == "magic_cloth"

        res_u = await rt.executor.execute_proposal(
            {"kind": "unmount_cloth", "slot_id": "phone_01", "data": {}}
        )
        assert res_u["confirmed"] is True
        assert rt.slots["phone_01"].data.target_kind == "web_mock"

        # Unconfirmed unmount pauses slot
        await rt.executor.execute_proposal(
            {
                "kind": "mount_cloth",
                "slot_id": "phone_01",
                "data": {"provider_id": "mc_test", "cloth_id": "demo", "route": "r1"},
            }
        )
        monkeypatch.setattr(proxy, "unmount", fake_unmount_fail)
        res_u2 = await rt.executor.execute_proposal(
            {"kind": "unmount_cloth", "slot_id": "phone_01", "data": {}}
        )
        assert res_u2["confirmed"] is False
        assert rt.slots["phone_01"].data.paused is True

        # Mount HTTP error pauses slot
        async def bad_mount(provider: Any, slot_id: str, choice: Any) -> Any:
            raise httpx.ConnectError("boom")

        monkeypatch.setattr(proxy, "mount", bad_mount)
        with pytest.raises(RuntimeError):
            await rt.executor.execute_proposal(
                {
                    "kind": "mount_cloth",
                    "slot_id": "phone_01",
                    "data": {"provider_id": "mc_test", "cloth_id": "demo", "route": "r1"},
                }
            )
    finally:
        await rt.store.close()


async def test_executor_review_error_branches_and_inspect_with_overlay(tmp_path: Path) -> None:
    from weaver.clients.llm import LLMNotConfiguredError
    from weaver.macros.engine import Conflict
    from weaver.macros.models import MacroGoal

    rt = _make_rt(tmp_path, _llm_cfg(vision=False))
    await rt.store.open()
    try:
        run = await rt.macros.enqueue(
            rt.slots["phone_01"].data,
            MacroGoal(skill="target_burst", params={"count": 1}),
            "step_by_step",
        )
        # Not awaiting approval -> Conflict
        with pytest.raises(Conflict):
            await rt.executor.review_macro_step(run.run_id, rt.llm)

        # Awaiting approval, no vision model -> LLMNotConfiguredError
        run.transition("AWAITING_APPROVAL")
        await rt.macros.save(run)
        with pytest.raises(LLMNotConfiguredError):
            await rt.executor.review_macro_step(run.run_id, rt.llm)

        # Enable vision model, no image -> ValueError
        rt.llm.config = _llm_cfg(vision=True)
        with pytest.raises(ValueError, match="无可用预览图像"):
            await rt.executor.review_macro_step(run.run_id, rt.llm)

        # Seed latest_overlay PNG and verify inspect_slot uses vision=True
        trace = "tr_" + "b" * 24
        img_dir = rt.cfg.artifacts / trace
        img_dir.mkdir(parents=True, exist_ok=True)
        png_bytes = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
            b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        (img_dir / "1-overlay.png").write_bytes(png_bytes)
        await rt.store.log(rt.rack, "phone_01", trace, "snapshot", file="1-overlay.png", stage="overlay")
        rt.llm.mock_handler = lambda _a, _m, _r: LLMResponse(text="phone_01 叠图清晰")
        insp = await rt.executor.inspect_slot("phone_01", rt.llm)
        assert insp.vision_used is True
        assert insp.frame_source == "latest_overlay"
    finally:
        await rt.store.close()
