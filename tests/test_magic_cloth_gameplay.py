from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import cv2
import numpy as np
import pytest

from weaver.artifacts import Artifacts
from weaver.brain.executor import BrainExecutor
from weaver.brain.models import Mission, MissionSpec, ShadowDecisionItem
from weaver.brain.observer import RackObserver
from weaver.brain.shadow import ShadowBrain
from weaver.clients.camera import now_ms
from weaver.clients.llm import LLMResponse, LLMRouter
from weaver.cloths.models import Cloth, ProviderRegistration, Skill
from weaver.cloths.registry import ProviderRegistry
from weaver.config import BrainConfig, LLMConfig, WeaverConfig
from weaver.loop.runner import SeeDecideActRunner, StaleFrame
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
    _viewport_bottom_empty,
    _viewport_entirely_empty,
)
from weaver.runtime.orchestrator import MultiSlotOrchestrator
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
            run_mode="autopilot",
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


async def test_slow_vlm_does_not_expire_observation(tmp_path: Path):
    slot = _make_slot()
    cfg = WeaverConfig(max_age_ms=80, artifacts=tmp_path)

    gw = SimpleNamespace(
        slots=AsyncMock(return_value={"phone_01": slot}),
        action=AsyncMock(return_value={"execution": {"final_gantry_mm": [56.0, 100.0]}}),
    )
    cam = SimpleNamespace(fresh=lambda ts: -50 <= now_ms() - ts <= cfg.max_age_ms)
    obs = ScreenObservation(image=_blank_obs().image, timestamp_ms=now_ms(), target=None, cards=())

    class _SlowVLMPolicy(VisionGuidedPolicy):
        async def decide_async(self, observation: ScreenObservation, s: Slot) -> Tap:
            await asyncio.sleep(0.18)
            return Tap(phone_id=s.slot_id, pixel_xy=(500.0, 900.0))

    vlm = _mock_vision_router({"action": "tap", "x_norm": 0.5, "y_norm": 0.5})
    policy = _SlowVLMPolicy(llm=vlm, goal_text="慢速定位", cloth_id="playground", route="whack")
    assert policy.intent_max_age_ms == 20_000
    runner = SeeDecideActRunner(cfg, gw, cam, policy=policy)  # type: ignore[arg-type]
    runner.out = Artifacts(tmp_path, "tr_" + "b" * 24)
    landed = await runner.execute_intent(slot, obs, await policy.decide_async(obs, slot))
    assert len(landed) == 2
    assert gw.action.await_count == 1

    # Sync / non-VLM policy still rejects expired frames strictly
    plain_runner = SeeDecideActRunner(cfg, gw, cam)  # type: ignore[arg-type]
    plain_runner.out = Artifacts(tmp_path, "tr_" + "c" * 24)
    stale_obs = ScreenObservation(
        image=_blank_obs().image, timestamp_ms=now_ms() - 500, target=None, cards=()
    )
    with pytest.raises(StaleFrame):
        await plain_runner.execute_intent(
            slot, stale_obs, Tap(phone_id="phone_01", pixel_xy=(500.0, 900.0))
        )


def test_draw_canvas_alternates_and_verifies_bottom_strip():
    slot = _make_slot()
    obs = _blank_obs()
    d0 = DrawCanvasPolicy(step_index=0, seed=1).decide(obs, slot)
    d1 = DrawCanvasPolicy(step_index=1, seed=1).decide(obs, slot)
    # Even step swipes up (end_y < start_y); odd step swipes down (end_y > start_y)
    assert d0.end_px[1] < d0.start_px[1]
    assert d1.end_px[1] > d1.start_px[1]

    # Small change in bottom status bar (e.g., taps: 15 -> 16 around y=0.96) passes verify
    after = _blank_obs()
    y = int(after.image.shape[0] * 0.96)
    cv2.rectangle(after.image, (220, y - 6), (260, y + 6), (30, 30, 30), -1)
    res = DrawCanvasPolicy().verify(obs, after)
    assert res.hit is True and res.signal == "canvas_stroked"


def test_card_swipe_diagonal_arc():
    slot = _make_slot()
    obs = _blank_obs()
    sw_r = CardSwipePolicy(direction="right", step_index=0, seed=1).decide(obs, slot)
    sw_l = CardSwipePolicy(direction="left", step_index=1, seed=1).decide(obs, slot)
    assert isinstance(sw_r, Swipe) and isinstance(sw_l, Swipe)
    # Strong horizontal swipe + alternating vertical component
    assert sw_r.end_px[0] - sw_r.start_px[0] > 400
    assert sw_r.end_px[1] < sw_r.start_px[1]
    assert sw_l.start_px[0] - sw_l.end_px[0] > 400
    assert sw_l.end_px[1] > sw_l.start_px[1]


async def test_vision_guided_history_and_qq_mock_vs_adb():
    slot = _make_slot()
    obs = _colored_cards_obs()
    vlm = _mock_vision_router({"action": "tap", "x_norm": 0.4, "y_norm": 0.4})
    vg = VisionGuidedPolicy(
        llm=vlm,
        goal_text="发送消息",
        cloth_id="qq",
        route="messages",
        cloth_backend="mock",
        previous_actions=("step1:tap(360,260)", "step2:swipe"),
        step_index=2,
        action_hint="tap",
    )
    tap = await vg.decide_async(obs, slot)
    assert isinstance(tap, Tap)
    req_sent = vlm.complete.call_args.args[1]  # type: ignore[attr-defined]
    content = req_sent.messages[1].content
    user_text = " ".join(
        p if isinstance(p, str) else getattr(p, "text", p.get("text", "") if isinstance(p, dict) else "")
        for p in content
    )
    assert "step1:tap(360,260)" in user_text
    assert "第3步" in user_text

    # qq mock tap with zero pixel change returns mock_tap_acknowledged
    ack = vg.verify(obs, obs)
    assert ack.hit is True and ack.signal == "mock_tap_acknowledged"

    # qq adb tap with zero pixel change MUST still fail verification
    vg_adb = VisionGuidedPolicy(
        llm=vlm,
        goal_text="发送消息",
        cloth_id="qq",
        route="messages",
        cloth_backend="adb",
        action_hint="tap",
    )
    assert isinstance(await vg_adb.decide_async(obs, slot), Tap)
    assert vg_adb.verify(obs, obs).hit is False

    # qq mock cloth_explore (auto) alternates up/down swipes
    s0 = VisionGuidedPolicy(
        goal_text="探索", cloth_id="qq", cloth_backend="mock", step_index=0, action_hint="auto"
    ).decide(obs, slot)
    s1 = VisionGuidedPolicy(
        goal_text="探索", cloth_id="qq", cloth_backend="mock", step_index=1, action_hint="auto"
    ).decide(obs, slot)
    assert isinstance(s0, Swipe) and s0.end_px[1] < s0.start_px[1]
    assert isinstance(s1, Swipe) and s1.end_px[1] > s1.start_px[1]


async def test_set_run_mode_autopilot_clears_stale_human_yield(tmp_path: Path):
    cfg = WeaverConfig(
        storage={"path": tmp_path / "m.db"},
        artifacts=tmp_path,
        llm=LLMConfig(
            providers={"m": {"protocol": "mock"}},
            models={"v": {"provider": "m", "model": "mock-v"}},
            routing={"router": ["v"], "planner": ["v"], "vision": []},
        ),
    )
    rt = MultiSlotOrchestrator(cfg)
    rt.connected = True
    rt.power_checked = True
    rt.arb.freeze(False)
    rt.brain.mark_human_activity("phone_01", "mount_cloth")
    assert rt.brain.is_yielded("phone_01") is True
    rt.set_run_mode("autopilot")
    assert rt.brain.is_yielded("phone_01") is False
    # Human activity AFTER entering autopilot still triggers yield
    rt.brain.mark_human_activity("phone_01", "operator")
    assert rt.brain.is_yielded("phone_01") is True
    await rt.http.aclose()


async def test_executor_qq_defaults_and_observer_extra_fields(tmp_path: Path):
    store = StateStore(tmp_path / "qq.db")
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
                        cloth_id="qq",
                        label="QQ",
                        routes=["messages", "chat"],
                        default_route="messages",
                        skills=[skills["send_message"], skills["like_latest_post"]],
                    )
                ],
            )
        )
        engine = MacroEngine("rack_01", store, cloths=reg)
        snap = SlotSnapshot(
            slot_id="phone_02",
            target_kind="magic_cloth",
            cloth_provider_id="mc",
            cloth_backend="mock",
            cartridge_id="qq",
            cloth_route="messages",
            control_mode="macro",
            failures=2,
        )
        fsm = SlotStateMachine(snap, 3)
        rt = SimpleNamespace(
            rack="rack_01",
            run_mode="autopilot",
            slots={"phone_02": fsm},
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
            busy=lambda _sid: True,
            broadcast=lambda: None,
        )
        executor = BrainExecutor(rt)  # type: ignore[arg-type]
        # Busy slot is rejected by observer/executor
        observer = RackObserver(rt)  # type: ignore[arg-type]
        payload, _ = observer.snapshot_digest()
        assert payload["run_mode"] == "autopilot"
        row = payload["slots"][0]
        assert row["busy"] is True
        assert row["failures"] == 2
        assert row["cloth_backend"] == "mock"
        assert row["recent_macro"] is None

        rt.busy = lambda _sid: False
        ok1, _, _ = await executor.execute_tier1(
            ShadowDecisionItem(
                kind="recommend_macro",
                slot_id="phone_02",
                action="发送私信",
                reason="测试默认值",
                params={"skill": "send_message", "params": {}},
            ),
            None,
        )
        ok2, _, _ = await executor.execute_tier1(
            ShadowDecisionItem(
                kind="recommend_macro",
                slot_id="phone_02",
                action="点赞最新动态",
                reason="测试默认值",
                params={"skill": "like_latest_post", "params": {}},
            ),
            None,
        )
        assert ok1 and ok2
        runs = list(engine.queue.values())
        assert runs[0].goal.params == {"target": "林同学", "text": "状态正常，继续联调"}
        assert runs[1].goal.params == {"target": "林同学"}
        assert engine.last_run["phone_02"]["skill"] == "like_latest_post"
    finally:
        await store.close()


async def test_empty_viewport_recovery_and_odd_step_direction_guard():
    slot = _make_slot()
    content_obs = _colored_cards_obs()
    assert _viewport_bottom_empty(content_obs.image) is False
    assert _viewport_entirely_empty(content_obs.image) is False

    # Bottom half empty (scrolled to end of QQ list)
    half_empty = _blank_obs(color=(241, 245, 249))
    cv2.rectangle(half_empty.image, (0, 0), (360, 100), (233, 165, 14), -1)
    cv2.rectangle(half_empty.image, (20, 160), (340, 320), (40, 180, 100), -1)
    assert _viewport_bottom_empty(half_empty.image) is True
    assert _viewport_entirely_empty(half_empty.image) is False

    # Entire viewport empty (overscrolled past bottom)
    full_empty = _blank_obs(color=(241, 245, 249))
    cv2.rectangle(full_empty.image, (0, 0), (360, 100), (233, 165, 14), -1)
    assert _viewport_bottom_empty(full_empty.image) is True
    assert _viewport_entirely_empty(full_empty.image) is True

    # CardSwipePolicy(direction="up") flips to pull-down when bottom is empty
    sw_recover = CardSwipePolicy(direction="up", step_index=0, seed=1).decide(half_empty, slot)
    assert isinstance(sw_recover, Swipe) and sw_recover.end_px[1] > sw_recover.start_px[1]

    # VisionGuidedPolicy auto-recovers on empty qq viewport and accepts mock_scroll_recovery
    vlm_up = _mock_vision_router(
        {"action": "swipe", "x_norm": 0.52, "y_norm": 0.72, "end_x_norm": 0.52, "end_y_norm": 0.30}
    )
    vg_empty = VisionGuidedPolicy(
        llm=vlm_up,
        goal_text="探索",
        cloth_id="qq",
        cloth_backend="mock",
        step_index=0,
        action_hint="auto",
    )
    rec = await vg_empty.decide_async(full_empty, slot)
    assert isinstance(rec, Swipe) and rec.end_px[1] > rec.start_px[1]
    assert vlm_up.complete.await_count == 0  # type: ignore[attr-defined]
    ver_mock = vg_empty.verify(full_empty, full_empty)
    assert ver_mock.hit is True and ver_mock.signal == "mock_scroll_recovery"

    # Under adb backend, empty viewport recovery still requires real visual delta
    vg_empty_adb = VisionGuidedPolicy(
        llm=vlm_up,
        goal_text="探索",
        cloth_id="qq",
        cloth_backend="adb",
        step_index=0,
        action_hint="auto",
    )
    rec_adb = await vg_empty_adb.decide_async(full_empty, slot)
    assert isinstance(rec_adb, Swipe) and rec_adb.end_px[1] > rec_adb.start_px[1]
    assert vg_empty_adb.verify(full_empty, full_empty).hit is False

    # On qq mock odd step, VLM upward swipe is flipped to downward swipe
    vg_odd = VisionGuidedPolicy(
        llm=vlm_up,
        goal_text="探索",
        cloth_id="qq",
        cloth_backend="mock",
        step_index=1,
        action_hint="auto",
    )
    flipped = await vg_odd.decide_async(content_obs, slot)
    assert isinstance(flipped, Swipe) and flipped.end_px[1] > flipped.start_px[1]


async def test_whack_avoids_red_trap_and_qq_adb_toolbar_reach():
    slot = _make_slot()
    # Dark arcade board with a large red trap (left) and smaller mint smile (right)
    arcade = _blank_obs(color=(34, 34, 47))
    cv2.rectangle(arcade.image, (40, 260), (150, 370), (76, 73, 255), -1)  # red BGR trap
    cv2.rectangle(arcade.image, (210, 260), (290, 340), (175, 219, 82), -1)  # mint BGR target
    intent = WhackPolicy(step_index=0).decide(arcade, slot)
    assert isinstance(intent, Tap)
    # Screen width 1206: mint target sits on right half (> 603)
    assert intent.pixel_xy[0] > slot.screen_resolution[0] * 0.5

    # Under qq + adb, VisionGuidedPolicy allows tapping the emoji toolbar at y_norm=0.94
    vlm_emoji = _mock_vision_router({"action": "tap", "x_norm": 0.73, "y_norm": 0.94})
    vg_qq_adb = VisionGuidedPolicy(
        llm=vlm_emoji,
        goal_text="点击底部笑脸表情图标",
        cloth_id="qq",
        route="chat",
        cloth_backend="adb",
        action_hint="tap",
    )
    emoji_tap = await vg_qq_adb.decide_async(arcade, slot)
    assert isinstance(emoji_tap, Tap)
    assert emoji_tap.pixel_xy[1] > slot.screen_resolution[1] * 0.925
    # Strict verification remains enforced on adb backend
    assert vg_qq_adb.verify(arcade, arcade).hit is False
