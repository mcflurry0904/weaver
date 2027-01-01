from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..clients.camera import now_ms
from ..clients.llm import LLMError, LLMMessage, LLMRequest, LLMRouter
from ..config import BrainConfig
from ..storage.store import StateStore
from .executor import TIER1_KINDS, TIER2_KIND_MAP, BrainExecutor, _has_vision_model
from .models import (
    DecisionKind,
    Mission,
    MissionSpec,
    ShadowDecisionItem,
    ShadowTickOutput,
    clean_ops_text,
)
from .observer import RackObserver

if TYPE_CHECKING:
    from .tuner import TuningController

logger = logging.getLogger(__name__)

_SHADOW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["summary", "decisions"],
    "properties": {
        "summary": {"type": "string"},
        "decisions": {
            "type": "array",
            "maxItems": 3,
            "items": {
                "type": "object",
                "required": ["kind", "action", "reason"],
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": [
                            "observe",
                            "inspect_slot",
                            "recommend_macro",
                            "recommend_charge",
                            "recommend_pause",
                            "recommend_recalibrate",
                            "recommend_tune",
                            "recommend_stop_mission",
                            "propose_mount_cloth",
                            "propose_resume_slot",
                            "propose_stop_mission",
                            "warn",
                            "noop",
                        ],
                    },
                    "slot_id": {"type": ["string", "null"]},
                    "action": {"type": "string"},
                    "reason": {"type": "string"},
                    "params": {"type": "object"},
                },
            },
        },
    },
}

_IGNORED_EVENTS = frozenset(
    {
        "brain.decision",
        "brain.updated",
        "brain.proposal",
        "mission.updated",
        "gantry.updated",
        "sentry.updated",
        "slot.telemetry",
    }
)


class ShadowBrain:
    """P2/P3 大脑调度器：待命/巡航为只读影子模式，托管模式执行 Tier 1 并提案 Tier 2。"""

    def __init__(
        self,
        observer: RackObserver,
        llm: LLMRouter,
        store: StateStore,
        emit: Callable[[str, str | None, dict[str, Any]], None],
        cfg: BrainConfig,
        rack_id: str,
        *,
        executor: BrainExecutor | None = None,
        tuner: TuningController | None = None,
        mode_getter: Callable[[], str] | None = None,
    ):
        self.observer = observer
        self.llm = llm
        self.store = store
        self.emit = emit
        self.cfg = cfg
        self.rack_id = rack_id
        self.executor = executor
        self.tuner = tuner
        self._mode_getter: Callable[[], str] = mode_getter or (lambda: "standby")
        self.active_mission: Mission | None = None
        self.pending_proposals: dict[str, dict[str, Any]] = {}
        self._human_yield_until_ms: dict[str, int] = {}
        self._event_flag = asyncio.Event()
        self._last_trigger = "init"
        self._last_digest: str | None = None
        self._last_eval_mono = 0.0
        self._last_auto_tune_mono = 0.0
        self._last_eval_ms: int | None = None
        self._last_summary = ""
        self._last_error: str | None = None
        self._last_skip_reason: str | None = None
        self._eval_count = 0
        self._skip_count = 0
        self._decision_count = 0
        self._error_count = 0
        self._lock = asyncio.Lock()
        self._tune_task: asyncio.Task[dict[str, Any]] | None = None

    async def close(self) -> None:
        task = self._tune_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass
        self._tune_task = None

    async def restore(self) -> None:
        rows = await self.store.missions(self.rack_id, limit=20)
        for row in rows:
            if row.get("status") == "ACTIVE":
                spec_raw = row.get("spec")
                if not isinstance(spec_raw, dict):
                    continue
                created_ms = int(row["created_ms"])
                expires_ms = int(row.get("expires_ms") or created_ms + 30 * 60_000)
                mission = Mission(
                    mission_id=str(row["mission_id"]),
                    rack_id=self.rack_id,
                    status="ACTIVE",
                    created_ms=created_ms,
                    updated_ms=int(row["updated_ms"]),
                    expires_ms=expires_ms,
                    spec=MissionSpec.model_validate(spec_raw),
                    stopped_reason=row.get("stopped_reason"),
                )
                if now_ms() >= mission.expires_ms:
                    mission.status = "COMPLETED"
                    mission.stopped_reason = "expired"
                    await self.store.save_mission(
                        self.rack_id, mission.mission_id, mission.status, mission.to_store_data()
                    )
                else:
                    self.active_mission = mission
                break
        existing = await self.store.brain_decisions(self.rack_id, limit=200)
        self._decision_count = len(existing)
        if existing:
            self._last_eval_ms = int(existing[0]["ts_ms"])
        pending_rows = await self.store.proposals(self.rack_id, status="PENDING", limit=50)
        self.pending_proposals = {row["proposal_id"]: row for row in pending_rows}

    def clear_human_yields(self) -> None:
        if self._human_yield_until_ms:
            self._human_yield_until_ms.clear()

    def mark_human_activity(self, slot_id: str, source: str = "operator") -> None:
        if not slot_id or self.cfg.human_yield_s <= 0:
            return
        until_ms = now_ms() + int(self.cfg.human_yield_s * 1000)
        self._human_yield_until_ms[slot_id] = max(
            self._human_yield_until_ms.get(slot_id, 0), until_ms
        )
        logger.debug("human yield slot=%s source=%s until=%d", slot_id, source, until_ms)
        self.emit("brain.updated", slot_id, self.summary())

    def is_yielded(self, slot_id: str | None) -> bool:
        if not slot_id:
            return False
        until_ms = self._human_yield_until_ms.get(slot_id)
        if until_ms is None:
            return False
        if now_ms() >= until_ms:
            self._human_yield_until_ms.pop(slot_id, None)
            return False
        return True

    def yielded_slots(self) -> dict[str, float]:
        now = now_ms()
        active: dict[str, float] = {}
        for sid, until_ms in list(self._human_yield_until_ms.items()):
            if now >= until_ms:
                self._human_yield_until_ms.pop(sid, None)
            else:
                active[sid] = round((until_ms - now) / 1000.0, 1)
        return active

    def on_event(self, kind: str, slot: str | None, data: dict[str, Any]) -> None:
        if kind in _IGNORED_EVENTS:
            return
        self._last_trigger = f"event:{kind}"
        self._event_flag.set()

    async def expire_if_needed(self) -> bool:
        mission = self.active_mission
        if mission is None or mission.status != "ACTIVE":
            return False
        if now_ms() < mission.expires_ms:
            return False
        mission.status = "COMPLETED"
        mission.stopped_reason = "expired"
        mission.updated_ms = now_ms()
        await self.store.save_mission(
            self.rack_id, mission.mission_id, mission.status, mission.to_store_data()
        )
        self.active_mission = None
        self.emit("mission.updated", None, {"mission": mission.model_dump(mode="json")})
        self._last_trigger = "mission:expired"
        self._event_flag.set()
        return True

    async def start_mission(self, spec: MissionSpec) -> Mission:
        known = set(self.observer.slot_ids())
        if spec.slots and known:
            unknown = [s for s in spec.slots if s not in known]
            if unknown:
                raise ValueError(f"包含未知机位: {', '.join(unknown)}")
        clean_spec = spec.model_copy(
            update={
                "title": clean_ops_text(spec.title, max_len=48, fallback="值守任务"),
                "slots": list(spec.slots) if spec.slots else sorted(known),
                "notes": clean_ops_text(spec.notes, max_len=140, fallback=""),
            }
        )
        if self.active_mission is not None and self.active_mission.status == "ACTIVE":
            await self.stop_mission(self.active_mission.mission_id, reason="replaced")
        ts = now_ms()
        mission = Mission(
            mission_id=f"ms_{uuid.uuid4().hex[:12]}",
            rack_id=self.rack_id,
            status="ACTIVE",
            created_ms=ts,
            updated_ms=ts,
            expires_ms=ts + clean_spec.duration_min * 60_000,
            spec=clean_spec,
        )
        await self.store.save_mission(
            self.rack_id, mission.mission_id, mission.status, mission.to_store_data()
        )
        self.active_mission = mission
        self.emit("mission.updated", None, {"mission": mission.model_dump(mode="json")})
        self._last_trigger = "mission:started"
        self._event_flag.set()
        return mission

    async def stop_mission(self, mission_id: str, *, reason: str = "manual_stop") -> Mission:
        target = self.active_mission
        if target is None or target.mission_id != mission_id:
            rows = await self.store.missions(self.rack_id, limit=50)
            matched = next((r for r in rows if r["mission_id"] == mission_id), None)
            if matched is None:
                raise KeyError(f"未找到 Mission: {mission_id}")
            target = Mission(
                mission_id=str(matched["mission_id"]),
                rack_id=self.rack_id,
                status="STOPPED",
                created_ms=int(matched["created_ms"]),
                updated_ms=now_ms(),
                expires_ms=int(matched.get("expires_ms") or matched["created_ms"]),
                spec=MissionSpec.model_validate(matched["spec"]),
                stopped_reason=reason,
            )
        else:
            target.status = "STOPPED"
            target.updated_ms = now_ms()
            target.stopped_reason = reason
            self.active_mission = None
        await self.store.save_mission(
            self.rack_id, target.mission_id, target.status, target.to_store_data()
        )
        self.emit("mission.updated", None, {"mission": target.model_dump(mode="json")})
        self._last_trigger = "mission:stopped"
        self._event_flag.set()
        return target

    async def _create_proposal(
        self,
        prop_kind: str,
        slot_id: str | None,
        summary: str,
        reason: str,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        for existing in self.pending_proposals.values():
            if existing.get("kind") == prop_kind and existing.get("slot_id") == slot_id:
                return existing
        proposal_id = f"pr_{uuid.uuid4().hex[:12]}"
        await self.store.save_proposal(
            self.rack_id,
            proposal_id,
            "PENDING",
            prop_kind,
            summary,
            reason,
            slot_id=slot_id,
            data=data,
        )
        stored = {
            "proposal_id": proposal_id,
            "ts_ms": now_ms(),
            "rack_id": self.rack_id,
            "slot_id": slot_id,
            "status": "PENDING",
            "kind": prop_kind,
            "summary": summary,
            "reason": reason,
            "data": data,
        }
        self.pending_proposals[proposal_id] = stored
        self.emit("brain.proposal", slot_id, {"proposal": stored})
        self.emit("brain.updated", None, self.summary())
        return stored

    async def approve_proposal(self, proposal_id: str) -> dict[str, Any]:
        proposal = self.pending_proposals.get(proposal_id) or await self.store.get_proposal(
            self.rack_id, proposal_id
        )
        if proposal is None:
            raise KeyError(f"未找到提案: {proposal_id}")
        if proposal.get("status") != "PENDING":
            raise ValueError(f"提案已处理: {proposal.get('status')}")
        if self.executor is None:
            raise RuntimeError("未挂载执行器")
        data = dict(proposal.get("data") or {})
        try:
            result = await self.executor.execute_proposal(proposal)
            data["result"] = result
            status = "APPROVED"
        except Exception as exc:
            data["error"] = clean_ops_text(str(exc), max_len=120, fallback="proposal_exec_failed")
            status = "FAILED"
            await self.store.update_proposal_status(self.rack_id, proposal_id, status, data=data)
            self.pending_proposals.pop(proposal_id, None)
            updated = {**proposal, "status": status, "data": data}
            self.emit("brain.proposal", proposal.get("slot_id"), {"proposal": updated})
            self.emit("brain.updated", None, self.summary())
            raise
        await self.store.update_proposal_status(self.rack_id, proposal_id, status, data=data)
        self.pending_proposals.pop(proposal_id, None)
        updated = {**proposal, "status": status, "data": data}
        self.emit("brain.proposal", proposal.get("slot_id"), {"proposal": updated})
        self.emit("brain.updated", None, self.summary())
        return updated

    async def reject_proposal(self, proposal_id: str) -> dict[str, Any]:
        proposal = self.pending_proposals.get(proposal_id) or await self.store.get_proposal(
            self.rack_id, proposal_id
        )
        if proposal is None:
            raise KeyError(f"未找到提案: {proposal_id}")
        if proposal.get("status") != "PENDING":
            raise ValueError(f"提案已处理: {proposal.get('status')}")
        data = dict(proposal.get("data") or {})
        data["rejected_ms"] = now_ms()
        await self.store.update_proposal_status(self.rack_id, proposal_id, "REJECTED", data=data)
        self.pending_proposals.pop(proposal_id, None)
        updated = {**proposal, "status": "REJECTED", "data": data}
        self.emit("brain.proposal", proposal.get("slot_id"), {"proposal": updated})
        self.emit("brain.updated", None, self.summary())
        return updated

    def list_pending_proposals(self) -> list[dict[str, Any]]:
        return sorted(
            self.pending_proposals.values(),
            key=lambda p: int(p.get("ts_ms") or 0),
            reverse=True,
        )

    async def run(self) -> None:
        while True:
            trigger = "heartbeat"
            try:
                await asyncio.wait_for(self._event_flag.wait(), timeout=self.cfg.heartbeat_s)
                self._event_flag.clear()
                trigger = self._last_trigger
                await asyncio.sleep(self.cfg.debounce_s)
                self._event_flag.clear()
            except TimeoutError:
                trigger = "heartbeat"
            except asyncio.CancelledError:
                raise
            try:
                await self.expire_if_needed()
                await self.evaluate_once(trigger=trigger, force=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._error_count += 1
                self._last_error = clean_ops_text(str(exc), max_len=120, fallback="brain_error")
                logger.warning("brain tick error: %s", exc)

    async def evaluate_once(
        self, *, trigger: str = "manual", force: bool = False
    ) -> dict[str, Any]:
        async with self._lock:
            await self.expire_if_needed()
            if not self.llm.describe().get("configured"):
                self._skip_count += 1
                self._last_skip_reason = "llm_unconfigured"
                self.emit("brain.updated", None, self.summary())
                return {"skipped": True, "reason": "llm_unconfigured", "decisions": []}

            snapshot, digest = self.observer.snapshot_digest(self.active_mission)
            if not force and digest == self._last_digest:
                self._skip_count += 1
                self._last_skip_reason = "digest_unchanged"
                return {
                    "skipped": True,
                    "reason": "digest_unchanged",
                    "digest": digest,
                    "decisions": [],
                }

            now_mono = time.monotonic()
            if not force and self._last_eval_mono > 0:
                if now_mono - self._last_eval_mono < self.cfg.min_interval_s:
                    self._skip_count += 1
                    self._last_skip_reason = "min_interval"
                    return {
                        "skipped": True,
                        "reason": "min_interval",
                        "digest": digest,
                        "decisions": [],
                    }

            autopilot_active = (
                self._mode_getter() == "autopilot" and self.executor is not None
            )
            mode_note = (
                "当前为托管模式：Tier 1 动作（recommend_macro/recommend_charge/recommend_pause/recommend_recalibrate）会自动执行，"
                "高危动作（propose_mount_cloth/propose_resume_slot/propose_stop_mission）只会生成待审提案。"
                if autopilot_active
                else "当前为影子观测模式：只记录运维观察与建议，不会执行任何控制动作。"
            )
            sys_prompt = (
                f"你是织布机调度器。{mode_note}\n"
                "只输出符合 schema 的严格 JSON 对象，禁止解释。\n"
                "语气要求：简短中文运维日志风格，禁止第一人称、表情符号、置信度百分比或推理链。\n"
                '输出格式：{"summary":"简短摘要","decisions":[{"kind":"observe|noop|warn|inspect_slot|recommend_macro|recommend_charge|recommend_pause|recommend_recalibrate|propose_mount_cloth|propose_resume_slot|propose_stop_mission","slot_id":"phone_01"或null,"action":"动作短语","reason":"简短原因","params":{}}]}\n'
                '动作参数约定：recommend_macro 的 params 为 {"skill":"<技能名>","params":{<必填参数>}}；'
                'propose_mount_cloth 的 params 为 {"provider_id":"...","cloth_id":"...","route":"..."}（取自 online_cloths）。\n'
                "魔法布托管规则：已挂载魔法布（target_kind='magic_cloth'）的机位不参与底层自动巡航；"
                "严禁向 busy=true 或 state != 'IDLE' 的机位下发 recommend_macro；"
                "若某机位 drift=true 且 busy=false 且未暂停，下发 recommend_recalibrate；"
                "托管模式下若某魔法布机位健康、空闲（busy=false 且 state='IDLE'）、未暂停且未被人工抢占（且符合活跃 Mission 约束），"
                "应优先结合机位当前 cloth_route 与原生 available_skills 选择匹配玩法并避免死循环只发同一个技能："
                "playground 若 route='whack' 优先 play_whack（{\"rounds\":3}）、route='cards' 优先 swipe_cards（{\"count\":3}）、"
                "route='canvas' 优先 draw_canvas（{\"strokes\":3}）、route 为 hub/pads/grid2048/fidget/bloom 时优先 cloth_explore（{\"steps\":3}），"
                "其余情况轮换上述技能；"
                "demo_social 优先 browse_feed（{\"count\":3}）或 cloth_explore（{\"steps\":3}）；"
                "qq 若 route='chat' 优先 send_message（{\"target\":\"林同学\",\"text\":\"状态正常，继续联调\"}）或 cloth_explore，"
                "route='messages' 轮换 send_message、like_latest_post（{\"target\":\"林同学\"}）、cloth_explore（{\"steps\":3}）；"
                "若 recent_macro.skill 刚执行过或失败，优先切换到其他可用技能。\n"
                f"decisions 最多返回 {self.cfg.max_decisions_per_tick} 条；状态稳定且无待互动魔法布机位时返回 1 条 noop 或 observe。"
            )
            user_prompt = json.dumps(
                {
                    "trigger": trigger,
                    "digest": digest,
                    "mode": "autopilot" if autopilot_active else "shadow",
                    "yielded_slots": self.yielded_slots(),
                    "state": snapshot,
                },
                ensure_ascii=False,
            )
            req = LLMRequest(
                messages=[
                    LLMMessage(role="system", content=sys_prompt),
                    LLMMessage(role="user", content=user_prompt),
                ],
                response_schema=_SHADOW_SCHEMA,
                max_tokens=512,
                temperature=0.0,
            )
            try:
                resp = await self.llm.complete("planner", req)
            except LLMError as exc:
                self._error_count += 1
                self._last_error = clean_ops_text(str(exc), max_len=120, fallback="llm_error")
                self.emit("brain.updated", None, self.summary())
                return {
                    "skipped": False,
                    "error": self._last_error,
                    "digest": digest,
                    "decisions": [],
                }

            raw = resp.parsed_json if isinstance(resp.parsed_json, dict) else {}
            try:
                parsed = ShadowTickOutput.model_validate(raw)
            except Exception:
                summary_fallback = clean_ops_text(resp.text, max_len=80, fallback="状态已记录")
                parsed = ShadowTickOutput(
                    summary=summary_fallback,
                    decisions=[
                        ShadowDecisionItem(
                            kind="observe",
                            slot_id=None,
                            action="记录状态",
                            reason=summary_fallback,
                        )
                    ],
                )

            known_slots = set(self.observer.slot_ids())
            inspect_observations: list[dict[str, Any]] = []
            inspect_rounds = 0
            if (
                self.cfg.max_inspect_rounds > 0
                and self.executor is not None
                and any(
                    d.kind == "inspect_slot" and d.slot_id in known_slots
                    for d in parsed.decisions
                )
            ):
                seen_sids: list[str] = []
                for d in parsed.decisions:
                    if d.kind == "inspect_slot" and d.slot_id in known_slots and d.slot_id not in seen_sids:
                        seen_sids.append(d.slot_id)
                        if len(seen_sids) >= 2:
                            break
                for sid in seen_sids:
                    try:
                        insp = await self.executor.inspect_slot(sid, self.llm)
                        inspect_observations.append(
                            {
                                "slot_id": insp.slot_id,
                                "vision_used": insp.vision_used,
                                "frame_source": insp.frame_source,
                                "summary": insp.summary,
                            }
                        )
                    except Exception as exc:
                        inspect_observations.append(
                            {
                                "slot_id": sid,
                                "vision_used": False,
                                "frame_source": "error",
                                "summary": clean_ops_text(str(exc), max_len=80, fallback="巡检失败"),
                            }
                        )
                if inspect_observations:
                    inspect_rounds = 1
                    follow_req = LLMRequest(
                        messages=[
                            LLMMessage(role="system", content=sys_prompt),
                            LLMMessage(role="user", content=user_prompt),
                            LLMMessage(role="assistant", content=json.dumps(parsed.model_dump(mode="json"), ensure_ascii=False)),
                            LLMMessage(
                                role="user",
                                content=json.dumps(
                                    {
                                        "instruction": "以下为只读巡检实测结果，请据此给出最终决策 JSON，不要再返回 inspect_slot。",
                                        "inspect_observations": inspect_observations,
                                    },
                                    ensure_ascii=False,
                                ),
                            ),
                        ],
                        response_schema=_SHADOW_SCHEMA,
                        max_tokens=512,
                        temperature=0.0,
                    )
                    try:
                        follow_resp = await self.llm.complete("planner", follow_req)
                        follow_raw = (
                            follow_resp.parsed_json
                            if isinstance(follow_resp.parsed_json, dict)
                            else {}
                        )
                        parsed = ShadowTickOutput.model_validate(follow_raw)
                        resp = follow_resp
                    except Exception as exc:
                        logger.debug("inspect follow-up fallback: %s", exc)

            mission_id = self.active_mission.mission_id if self.active_mission else None
            logged: list[dict[str, Any]] = []
            actions_taken = 0
            items = parsed.decisions[: self.cfg.max_decisions_per_tick]
            if not items:
                items = [
                    ShadowDecisionItem(
                        kind="noop",
                        slot_id=None,
                        action="保持待命",
                        reason=clean_ops_text(parsed.summary, max_len=100, fallback="状态无异常"),
                    )
                ]
            for item in items:
                slot_id = item.slot_id if item.slot_id in known_slots else None
                kind: DecisionKind = item.kind
                action = clean_ops_text(item.action, max_len=60, fallback="记录状态")
                reason = clean_ops_text(item.reason, max_len=120, fallback="状态正常")
                shadow = True
                extra: dict[str, Any] = {
                    "digest": digest,
                    "trigger": trigger,
                    "provider": resp.provider,
                    "model": resp.model,
                    "latency_ms": resp.latency_ms,
                }
                if inspect_observations:
                    extra["inspect_observations"] = inspect_observations
                if autopilot_active and self.executor is not None:
                    if self.is_yielded(slot_id):
                        extra["skipped_reason"] = "human_preempted"
                    elif kind == "recommend_tune":
                        if self._mode_getter() != "autopilot":
                            extra["skipped_reason"] = "mode_changed"
                        elif actions_taken >= self.cfg.max_actions_per_tick:
                            extra["skipped_reason"] = "max_actions_reached"
                        elif self.tuner is None or not self.tuner.status().get("arena_configured"):
                            extra["skipped_reason"] = "arena_unconfigured"
                        elif self._tune_task is not None and not self._tune_task.done():
                            extra["skipped_reason"] = "tune_in_progress"
                        elif (
                            self._last_auto_tune_mono > 0
                            and time.monotonic() - self._last_auto_tune_mono
                            < self.cfg.auto_tune_cooldown_s
                        ):
                            extra["skipped_reason"] = "tune_cooldown"
                        else:
                            max_score = (
                                self.active_mission.spec.max_arena_score
                                if self.active_mission
                                else None
                            )
                            raw_patch = item.params.get("patch")
                            patch = raw_patch if isinstance(raw_patch, dict) else None
                            bscore_raw = item.params.get("baseline_score")
                            bscore = (
                                float(bscore_raw)
                                if bscore_raw is not None
                                else None
                            )
                            cand_run_id = (
                                str(item.params["candidate_run_id"])
                                if item.params.get("candidate_run_id")
                                else None
                            )
                            duration_s = int(item.params.get("duration_s") or 15)
                            tuner = self.tuner

                            async def _run_tune(
                                _tuner: TuningController = tuner,
                                _patch: dict[str, Any] | None = patch,
                                _bscore: float | None = bscore,
                                _cand_id: str | None = cand_run_id,
                                _max_score: float | None = max_score,
                                _duration_s: int = duration_s,
                                _reason: str = reason,
                            ) -> dict[str, Any]:
                                try:
                                    exp = await _tuner.run_experiment(
                                        patch=_patch,
                                        baseline_score=_bscore,
                                        candidate_run_id=_cand_id,
                                        max_arena_score=_max_score,
                                        duration_s=_duration_s,
                                        rationale=_reason,
                                    )
                                    self._last_auto_tune_mono = time.monotonic()
                                    self.emit("brain.updated", None, self.summary())
                                    return exp
                                except asyncio.CancelledError:
                                    raise
                                except Exception as exc:
                                    self._error_count += 1
                                    self._last_error = clean_ops_text(
                                        str(exc), max_len=120, fallback="调优实验失败"
                                    )
                                    logger.warning("background auto-tune failed: %s", exc)
                                    self.emit("brain.updated", None, self.summary())
                                    raise

                            def _on_tune_done(t: asyncio.Task[dict[str, Any]]) -> None:
                                if not t.cancelled():
                                    t.exception()

                            self._last_auto_tune_mono = time.monotonic()
                            self._tune_task = asyncio.create_task(_run_tune())
                            self._tune_task.add_done_callback(_on_tune_done)
                            shadow = False
                            extra["executed"] = True
                            extra["tune_dispatched"] = True
                            extra["tune_status"] = "RUNNING"
                            actions_taken += 1
                    elif kind in TIER2_KIND_MAP:
                        if self._mode_getter() != "autopilot":
                            extra["skipped_reason"] = "mode_changed"
                        else:
                            prop_kind = TIER2_KIND_MAP[kind]
                            prop_data = dict(item.params)
                            if prop_kind == "stop_mission" and mission_id:
                                prop_data.setdefault("mission_id", mission_id)
                            prop = await self._create_proposal(
                                prop_kind, slot_id, action, reason, prop_data
                            )
                            extra["proposal_id"] = prop["proposal_id"]
                    elif kind in TIER1_KINDS:
                        if self._mode_getter() != "autopilot":
                            extra["skipped_reason"] = "mode_changed"
                        elif actions_taken >= self.cfg.max_actions_per_tick:
                            extra["skipped_reason"] = "max_actions_reached"
                        else:
                            executed, note, exec_meta = await self.executor.execute_tier1(
                                item.model_copy(update={"slot_id": slot_id}),
                                self.active_mission,
                            )
                            shadow = not executed
                            extra["executed"] = executed
                            extra["exec_note"] = note
                            if exec_meta:
                                extra["exec_meta"] = exec_meta
                            if executed:
                                actions_taken += 1
                    elif kind == "inspect_slot" and slot_id:
                        try:
                            inspected = await self.executor.inspect_slot(slot_id, self.llm)
                            extra["inspect_summary"] = inspected.summary
                        except Exception:
                            pass

                await self.store.log_brain_decision(
                    self.rack_id,
                    kind,
                    action,
                    reason,
                    slot_id=slot_id,
                    mission_id=mission_id,
                    shadow=shadow,
                    data=extra,
                )
                self._decision_count += 1
                event_item = {
                    "ts_ms": now_ms(),
                    "rack_id": self.rack_id,
                    "slot_id": slot_id,
                    "mission_id": mission_id,
                    "kind": kind,
                    "action": action,
                    "reason": reason,
                    "shadow": shadow,
                    "data": extra,
                }
                logged.append(event_item)
                self.emit("brain.decision", slot_id, event_item)

            self._last_digest = digest
            self._last_eval_mono = time.monotonic()
            self._last_eval_ms = now_ms()
            self._last_summary = clean_ops_text(parsed.summary, max_len=100, fallback="状态已记录")
            self._last_error = None
            self._last_skip_reason = None
            self._eval_count += 1
            self.emit("brain.updated", None, self.summary())
            return {
                "skipped": False,
                "mode": "autopilot" if self._mode_getter() == "autopilot" else "shadow",
                "digest": digest,
                "summary": self._last_summary,
                "provider": resp.provider,
                "model": resp.model,
                "latency_ms": resp.latency_ms,
                "actions_taken": actions_taken,
                "inspect_rounds": inspect_rounds,
                "decisions": logged,
            }

    def summary(self) -> dict[str, Any]:
        arena_ok = bool(self.tuner and self.tuner.status().get("arena_configured"))
        tune_running = self._tune_task is not None and not self._tune_task.done()
        tune_ready = (
            arena_ok
            and not tune_running
            and (
                self._last_auto_tune_mono == 0.0
                or time.monotonic() - self._last_auto_tune_mono >= self.cfg.auto_tune_cooldown_s
            )
        )
        return {
            "mode": "autopilot" if self._mode_getter() == "autopilot" else "shadow",
            "configured": bool(self.llm.describe().get("configured")),
            "vision_configured": _has_vision_model(self.llm),
            "auto_tune_ready": tune_ready,
            "pending_proposals": len(self.pending_proposals),
            "yielded_slots": self.yielded_slots(),
            "eval_count": self._eval_count,
            "skip_count": self._skip_count,
            "decision_count": self._decision_count,
            "error_count": self._error_count,
            "last_eval_ms": self._last_eval_ms,
            "last_digest": self._last_digest,
            "last_summary": self._last_summary,
            "last_skip_reason": self._last_skip_reason,
            "last_error": self._last_error,
        }

    def status(self) -> dict[str, Any]:
        return self.summary() | {
            "mission": self.active_mission.model_dump(mode="json")
            if self.active_mission
            else None,
            "proposals": self.list_pending_proposals(),
            "debounce_s": self.cfg.debounce_s,
            "heartbeat_s": self.cfg.heartbeat_s,
            "min_interval_s": self.cfg.min_interval_s,
            "human_yield_s": self.cfg.human_yield_s,
        }
