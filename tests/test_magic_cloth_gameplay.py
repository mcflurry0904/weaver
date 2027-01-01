from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import cv2
import numpy as np
import pytest

from weaver.brain.executor import BrainExecutor
from weaver.brain.models import Mission, MissionSpec, ShadowDecisionItem
from weaver.brain.observer import RackObserver
from weaver.brain.shadow import ShadowBrain
from weaver.clients.llm import LLMResponse, LLMRouter
from weaver.cloths.models import Cloth, ProviderRegistration, Skill
from weaver.cloths.registry import ProviderRegistry
from weaver.config import BrainConfig, LLMConfig
from weaver.macros.engine import MacroEngine
from weaver.macros.models import MacroGoal, MacroRun, MacroStep
from weaver.macros.review import PendingReview, Review
from weaver.macros.skills import VISUAL_SKILLS, cloth_steps
from weaver.models import CalibrationPoints, ScreenObservation, Slot, SlotSnapshot, Swipe, Tap
from weaver.policies.magic_cloth import (
    CardSwipePolicy,
    DrawCanvasPolicy,
    VisionGuidedPolicy,
    WhackPolicy,
)
from weaver.scheduler.fsm import SlotStateMachine
from weaver.storage.store import StateStore
from weaver.vision.geometry import rectangle


def _make_slot(slot_id: str = "phone_01") -> Slot:
    return Slot(
        slot_id=slot_id,
        model_name="mock",
        screen_resolution=(1080, 2400),
        safe_margin_mm=2.0,
        calibration_points=CalibrationPoints(
            pixel=rectangle((1080, 2400)),
            physical_mm=[[20.0, 20.0], [92.0, 20.0], [92.0, 180.0], [20.0, 180.0]],
        ),
    )


def _blank_obs(color=(245, 245, 245), *, cards: tuple[float, ...] = ()) -> ScreenObservation:
    im = np.full((800, 360, 3), color, dtype=np.uint8)
    return ScreenObservation(image=im, timestamp_ms=100, target=None, cards=cards)


def _colored_cards_obs() -> ScreenObservation:
    im = np.full((800, 360, 3), (242, 244, 248), dtype=np.uint8)
    cv2.rectangle(im, (30, 160), (330, 300), (235, 120, 40), -1)
    cv2.rectangle(im, (30, 340), (330, 480), (60, 190, 90), -1)
    cv2.rectangle(im, (30, 520), (330, 660), (180, 60, 200), -1)
    return ScreenObservation(image=im, timestamp_ms=100, target=None, cards=())


def _mock_vision_router(payload: dict) -> LLMRouter:
    cfg = LLMConfig(
        providers={"m": {"protocol": "mock"}},
        models={
            "v": {
                "provider": "m",
                "model": "mock-v",
                "capabilities": {"vision": True, "tools": True, "structured_output": "json_object"},
            }
        },
        routing={"router": ["v"], "planner": ["v"], "vision": ["v"]},
    )
    router = LLMRouter(cfg)
    router.complete = AsyncMock(  # type: ignore[method-assign]
        return_value=LLMResponse(
            text=json.dumps(payload),
            parsed_json=payload,
            provider="m",
            model="mock-v",
            latency_ms=12,
        )
    )
    return router


def _official_skills() -> dict[str, Skill]:
    return {
        "play_whack": Skill(
            skill="play_whack",
            label="追光打地鼠连击",
            parameters={
                "type": "object",
                "properties": {"rounds": {"type": "integer", "minimum": 1}},
                "required": ["rounds"],
                "additionalProperties": False,
            },
        ),
        "swipe_cards": Skill(
            skill="swipe_cards",
            label="海报滑滑乐连滑",
            parameters={
                "type": "object",
                "properties": {"count": {"type": "integer", "minimum": 1}},
                "required": ["count"],
                "additionalProperties": False,
            },
        ),
        "draw_canvas": Skill(
            skill="draw_canvas",
            label="画坊连续轨迹绘制",
            parameters={
                "type": "object",
                "properties": {"strokes": {"type": "integer", "minimum": 1}},
                "required": ["strokes"],
                "additionalProperties": False,
            },
        ),
        "browse_feed": Skill(
            skill="browse_feed",
            label="浏览并点赞",
            parameters={
                "type": "object",
                "properties": {"count": {"type": "integer", "minimum": 1}},
                "required": ["count"],
                "additionalProperties": False,
            },
        ),
        "send_message": Skill(
            skill="send_message",
            label="发送私信",
            parameters={
                "type": "object",
                "properties": {"target": {"type": "string"}, "text": {"type": "string"}},
                "required": ["target", "text"],
                "additionalProperties": False,
            },
        ),
        "like_latest_post": Skill(
            skill="like_latest_post",
            label="点赞最新动态",
            parameters={
                "type": "object",
                "properties": {"target": {"type": "string"}},
                "required": ["target"],
                "additionalProperties": False,
            },
        ),
    }


def test_all_six_magic_cloth_skills_equipped_and_expanded():
    skills = _official_skills()
    for name in skills:
        assert name in VISUAL_SKILLS

    s_whack = cloth_steps(
        skills["play_whack"],
        MacroGoal(skill="play_whack", params={"rounds": 3}),
        cloth_id="playground",
        route="whack",
    )
    assert len(s_whack) == 3 and all(s.phase == "whack" for s in s_whack)

    s_swipe = cloth_steps(
        skills["swipe_cards"],
        MacroGoal(skill="swipe_cards", params={"count": 2}),
        cloth_id="playground",
        route="cards",
    )
    assert len(s_swipe) == 2 and all(s.phase == "swipe_card" for s in s_swipe)

    s_draw = cloth_steps(
        skills["draw_canvas"],
        MacroGoal(skill="draw_canvas", params={"strokes": 4}),
        cloth_id="playground",
        route="canvas",
    )
    assert len(s_draw) == 4 and all(s.phase == "draw_canvas" for s in s_draw)

    s_feed = cloth_steps(
        skills["browse_feed"],
        MacroGoal(skill="browse_feed", params={"count": 2}),
        cloth_id="demo_social",
        route="feed",
    )
    assert [s.phase for s in s_feed] == ["swipe", "swipe", "engage"]

    s_msg = cloth_steps(
        skills["send_message"],
        MacroGoal(skill="send_message", params={"target": "林同学", "text": "你好"}),
        cloth_id="qq",
        route="messages",
    )
    assert [s.phase for s in s_msg] == ["vision_act", "vision_act"]
    assert s_msg[1].risk is True

    s_like = cloth_steps(
        skills["like_latest_post"],
        MacroGoal(skill="like_latest_post", params={"target": "陈工"}),
        cloth_id="qq",
        route="messages",
    )
    assert [s.phase for s in s_like] == ["swipe_card", "vision_act"]
    assert s_like[1].risk is True


async def test_whack_card_draw_and_vision_policies_cv_and_vlm():
    slot = _make_slot()
    obs = _colored_cards_obs()

    # WhackPolicy deterministic CV fallback + visual verify
    whack = WhackPolicy(step_index=1, cloth_id="playground", route="whack")
    tap = await whack.decide_async(obs, slot)
    assert isinstance(tap, Tap)
    after = _colored_cards_obs()
    cv2.circle(after.image, (180, 410), 28, (255, 255, 255), -1)
    assert whack.verify(obs, after).hit is True
    assert whack.verify(obs, obs).hit is False

    # WhackPolicy VLM clamping strictly stays within safe zone
    vlm = _mock_vision_router({"action": "tap", "x_norm": 0.99, "y_norm": 0.01})
    whack_vlm = WhackPolicy(llm=vlm, cloth_id="playground", route="whack")
    clamped = await whack_vlm.decide_async(obs, slot)
    assert isinstance(clamped, Tap)
    assert clamped.pixel_xy[0] <= 1080 * 0.95
    assert clamped.pixel_xy[1] >= 2400 * 0.11

    # CardSwipePolicy alternates horizontal & supports upward
    card_r = CardSwipePolicy(direction="auto", step_index=0, seed=1)
    card_l = CardSwipePolicy(direction="auto", step_index=1, seed=1)
    sw_r = card_r.decide(_blank_obs(), slot)
    sw_l = card_l.decide(_blank_obs(), slot)
    assert isinstance(sw_r, Swipe) and sw_r.end_px[0] > sw_r.start_px[0]
    assert isinstance(sw_l, Swipe) and sw_l.end_px[0] < sw_l.start_px[0]
    shifted = ScreenObservation(
        image=np.roll(obs.image, -60, axis=0), timestamp_ms=101, target=None, cards=()
    )
    assert card_r.verify(obs, shifted).hit is True

    # DrawCanvasPolicy produces distinct geometric strokes & verifies change
    d0 = DrawCanvasPolicy(step_index=0, seed=1).decide(obs, slot)
    d1 = DrawCanvasPolicy(step_index=1, seed=1).decide(obs, slot)
    assert d0.start_px != d1.start_px or d0.end_px != d1.end_px
    drawn = _blank_obs()
    cv2.line(drawn.image, (80, 240), (280, 240), (20, 20, 20), 6)
    assert DrawCanvasPolicy().verify(_blank_obs(), drawn).hit is True

    # VisionGuidedPolicy works with both VLM and CV fallback
    vg_vlm = VisionGuidedPolicy(
        llm=_mock_vision_router({"action": "tap", "x_norm": 0.5, "y_norm": 0.5}),
        goal_text="点击卡片",
        cloth_id="qq",
        route="messages",
    )
    vt = await vg_vlm.decide_async(obs, slot)
    assert isinstance(vt, Tap)
    assert vg_vlm.verify(_blank_obs(), drawn).hit is True


async def test_catalog_explore_fallback_recalibrate_and_review_snap(tmp_path: Path):
    store = StateStore(tmp_path / "t.db")
    await store.open()
    try:
        reg = ProviderRegistry(lambda *_: None)
        reg.register(
            ProviderRegistration(
                provider_id="mc",
                name="MC",
                base_url="http://127.0.0.1:8795",
                ttl_sec=60,
                slot_bindings=[],
                cloths=[
                    Cloth(
                        cloth_id="_template",
                        label="样板",
                        routes=["feed"],
                        default_route="feed",
                        skills=[],
                    ),
                    Cloth(
                        cloth_id="training",
                        label="训练",
                        routes=["dot"],
                        default_route="dot",
                        skills=[
                            Skill(
                                skill="unique_skill",
                                label="未装配",
                                parameters={"type": "object"},
                            )
                        ],
                    ),
                ],
            )
        )
        engine = MacroEngine("rack_01", store, cloths=reg)
        tpl_cat = engine.catalog("magic_cloth", "_template", "mc")
        assert [x["skill"] for x in tpl_cat] == ["cloth_explore"]

        tr_cat = engine.catalog("magic_cloth", "training", "mc")
        assert tr_cat[0]["unavailable_reason"]

        snap = SlotSnapshot(
            slot_id="phone_01",
            target_kind="magic_cloth",
            cloth_provider_id="mc",
            cartridge_id="_template",
            cloth_route="feed",
        )
        r_exp = await engine.enqueue(snap, MacroGoal(skill="cloth_explore", params={"steps": 2}))
        assert len(r_exp.steps) == 2 and r_exp.steps[0].phase == "vision_act"

        r_rec = await engine.enqueue(snap, MacroGoal(skill="recalibrate_slot", params={}))
        assert r_rec.steps[0].phase == "recalibrate"

        # Review.plan snaps minor approved VLM jitter (<=40px) for vision_act
        step = MacroStep(
            phase="vision_act",
            description="点击按钮",
            intent=Tap(phone_id="phone_01", pixel_xy=(500.0, 900.0)).model_dump(mode="json"),
        )
        run = MacroRun(
            rack_id="rack_01",
            slot_id="phone_01",
            goal=MacroGoal(skill="cloth_explore", params={"steps": 1}),
            label="探索",
            status="APPROVED",
            steps=[step],
            execution_mode="step_by_step",
        )
        review = Review(run)
        out = SimpleNamespace(trace="tr_" + "a" * 24, index=1, preview=lambda *_: None)
        snapped = review.plan(
            out, _make_slot(), _blank_obs(), Tap(phone_id="phone_01", pixel_xy=(520.0, 912.0))
        )
        assert isinstance(snapped, Tap)
        assert snapped.pixel_xy == (500.0, 900.0)

        # Far-off target still triggers PendingReview
        run2 = run.model_copy(deep=True)
        review2 = Review(run2)
        with pytest.raises(PendingReview):
            review2.plan(
                out, _make_slot(), _blank_obs(), Tap(phone_id="phone_01", pixel_xy=(700.0, 900.0))
            )
    finally:
        await store.close()


async def test_observer_and_autopilot_brain_play_magic_cloth(tmp_path: Path):
    store = StateStore(tmp_path / "b.db")
    await store.open()
    try:
        reg = ProviderRegistry(lambda *_: None)
        skills = _official_skills()
        reg.register(
            ProviderRegistration(
                provider_id="mc",
                name="MC",
                base_url="http://127.0.0.1:8795",
                ttl_sec=60,
                slot_bindings=[],
                cloths=[
                    Cloth(
                        cloth_id="playground",
                        label="玩具箱",
                        routes=["whack", "canvas", "cards"],
                        default_route="whack",
                        skills=[skills["play_whack"], skills["draw_canvas"], skills["swipe_cards"]],
                    )
                ],
            )
        )
        engine = MacroEngine("rack_01", store, cloths=reg)
        snap = SlotSnapshot(
            slot_id="phone_01",
            target_kind="magic_cloth",
            cloth_provider_id="mc",
            cartridge_id="playground",
            cloth_route="canvas",
            control_mode="macro",
        )
        fsm = SlotStateMachine(snap, 3)
        emitted: list[tuple[str, str | None, dict]] = []
        rt = SimpleNamespace(
            rack="rack_01",
            slots={"phone_01": fsm},
            cloths=reg,
            macros=engine,
            connected=True,
            ready=True,
            standby=False,
            auto_cruise_enabled=False,
            current=None,
            breaker=SimpleNamespace(state="CLOSED", paused=False),
            gw=SimpleNamespace(stopped=SimpleNamespace(is_set=lambda: False)),
            arb=SimpleNamespace(queue=[], changed=SimpleNamespace(set=lambda: None)),
            charging_count=lambda: 0,
            busy=lambda _sid: False,
            broadcast=lambda: None,
        )
        observer = RackObserver(rt)  # type: ignore[arg-type]
        digest_payload, _ = observer.snapshot_digest()
        assert digest_payload["online_cloths"][0]["cloth_id"] == "playground"
        slot_row = digest_payload["slots"][0]
        assert slot_row["cloth_route"] == "canvas"
        skill_names = [s["skill"] for s in slot_row["available_skills"]]
        assert "draw_canvas" in skill_names and "cloth_explore" in skill_names

        # Executor respects Mission allowed_cloths
        executor = BrainExecutor(rt)  # type: ignore[arg-type]
        blocked_mission = Mission(
            mission_id="m1",
            rack_id="rack_01",
            status="ACTIVE",
            created_ms=1,
            updated_ms=1,
            expires_ms=9999999999999,
            spec=MissionSpec(title="仅qq", slots=["phone_01"], allowed_cloths=["qq"]),
        )
        ok, msg, _ = await executor.execute_tier1(
            ShadowDecisionItem(
                kind="recommend_macro",
                slot_id="phone_01",
                action="画坊绘制",
                reason="测试限制",
                params={"skill": "draw_canvas", "params": {}},
            ),
            blocked_mission,
        )
        assert not ok and "允许载体" in msg

        # Brain dispatches draw_canvas with default strokes=3 in autopilot
        llm = _mock_vision_router(
            {
                "summary": "安排玩具箱绘图",
                "decisions": [
                    {
                        "kind": "recommend_macro",
                        "slot_id": "phone_01",
                        "action": "执行画坊绘制",
                        "reason": "魔法布机位空闲",
                        "params": {"skill": "draw_canvas", "params": {}},
                    }
                ],
            }
        )
        brain = ShadowBrain(
            observer,
            llm,
            store,
            lambda k, s, d: emitted.append((k, s, d)),
            BrainConfig(min_interval_s=0.0),
            "rack_01",
            executor=executor,
            mode_getter=lambda: "autopilot",
        )
        res = await brain.evaluate_once(force=True)
        assert res["decisions"]
        assert len(engine.queue) == 1
        enqueued = next(iter(engine.queue.values()))
        assert enqueued.goal.skill == "draw_canvas"
        assert enqueued.goal.params == {"strokes": 3}
    finally:
        await store.close()
