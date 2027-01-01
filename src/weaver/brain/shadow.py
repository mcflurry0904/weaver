from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

from ..clients.camera import now_ms
from ..clients.llm import LLMError, LLMMessage, LLMRequest, LLMRouter
from ..config import BrainConfig
from ..storage.store import StateStore
from .models import (
    DecisionKind,
    Mission,
    MissionSpec,
    ShadowDecisionItem,
    ShadowTickOutput,
    clean_ops_text,
)
from .observer import RackObserver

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
                            "recommend_macro",
                            "recommend_charge",
                            "recommend_pause",
                            "recommend_recalibrate",
                            "recommend_stop_mission",
                            "warn",
                            "noop",
                        ],
                    },
                    "slot_id": {"type": ["string", "null"]},
                    "action": {"type": "string"},
                    "reason": {"type": "string"},
                },
            },
        },
    },
}

_IGNORED_EVENTS = frozenset(
    {
        "brain.decision",
        "brain.updated",
        "mission.updated",
        "gantry.updated",
        "sentry.updated",
        "slot.telemetry",
    }
)


class ShadowBrain:
    """P2 影子大脑：只观察、只记录 shadow=True，零控制写入。"""

    def __init__(
        self,
        observer: RackObserver,
        llm: LLMRouter,
        store: StateStore,
        emit: Callable[[str, str | None, dict[str, Any]], None],
        cfg: BrainConfig,
        rack_id: str,
    ):
        self.observer = observer
        self.llm = llm
        self.store = store
        self.emit = emit
        self.cfg = cfg
        self.rack_id = rack_id
        self.active_mission: Mission | None = None
        self._event_flag = asyncio.Event()
        self._last_trigger = "init"
        self._last_digest: str | None = None
        self._last_eval_mono = 0.0
        self._last_eval_ms: int | None = None
        self._last_summary = ""
        self._last_error: str | None = None
        self._last_skip_reason: str | None = None
        self._eval_count = 0
        self._skip_count = 0
        self._decision_count = 0
        self._error_count = 0
        self._lock = asyncio.Lock()

    async def restore(self) -> None:
        rows = await self.store.missions(self.rack_id, limit=20)
        for row in rows:
            if row.get("status") == "ACTIVE":
                spec_raw = row.get("spec")
                if not isinstance(spec_raw, dict):
                    continue
                created_ms = int(row["created_ms"])
                expires_ms = int(
                    row.get("expires_ms") or created_ms + 30 * 60_000
                )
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
        # 清理异常/禁词并验证机位列表
        known = set(self.observer.slot_ids())
        if spec.slots and known:
            unknown = [s for s in spec.slots if s not in known]
            if unknown:
                raise ValueError(f"包含未知机位: {', '.join(unknown)}")
        clean_spec = spec.model_copy(
            update={
                "title": clean_ops_text(spec.title, max_len=48, fallback="影子值守任务"),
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

    async def run(self) -> None:
        while True:
            trigger = "heartbeat"
            try:
                await asyncio.wait_for(self._event_flag.wait(), timeout=self.cfg.heartbeat_s)
                self._event_flag.clear()
                trigger = self._last_trigger
                await asyncio.sleep(self.cfg.debounce_s)
                # 合并防抖窗口内的连续事件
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
                self._last_error = clean_ops_text(str(exc), max_len=120, fallback="shadow_error")
                logger.warning("shadow brain tick error: %s", exc)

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
                return {"skipped": True, "reason": "digest_unchanged", "digest": digest, "decisions": []}

            now_mono = time.monotonic()
            if not force and self._last_eval_mono > 0:
                if now_mono - self._last_eval_mono < self.cfg.min_interval_s:
                    self._skip_count += 1
                    self._last_skip_reason = "min_interval"
                    return {"skipped": True, "reason": "min_interval", "digest": digest, "decisions": []}

            sys_prompt = (
                "你是织布机影子观测器，仅记录运维观察和建议，不能执行任何控制动作。\n"
                "只输出符合 schema 的严格 JSON 对象，禁止解释。\n"
                "语气要求：简短中文运维日志风格，禁止第一人称、表情符号、置信度百分比或推理链。\n"
                '输出格式：{"summary":"简短摘要","decisions":[{"kind":"observe|noop|warn|recommend_macro|recommend_charge|recommend_pause|recommend_recalibrate|recommend_stop_mission","slot_id":"phone_01"或null,"action":"动作短语","reason":"简短原因"}]}\n'
                f"decisions 最多返回 {self.cfg.max_decisions_per_tick} 条；状态稳定时返回 1 条 noop 或 observe。"
            )
            user_prompt = json.dumps(
                {"trigger": trigger, "digest": digest, "state": snapshot},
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
                return {"skipped": False, "error": self._last_error, "digest": digest, "decisions": []}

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
            mission_id = self.active_mission.mission_id if self.active_mission else None
            logged: list[dict[str, Any]] = []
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
                extra = {
                    "digest": digest,
                    "trigger": trigger,
                    "provider": resp.provider,
                    "model": resp.model,
                    "latency_ms": resp.latency_ms,
                }
                await self.store.log_brain_decision(
                    self.rack_id,
                    kind,
                    action,
                    reason,
                    slot_id=slot_id,
                    mission_id=mission_id,
                    shadow=True,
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
                    "shadow": True,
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
                "digest": digest,
                "summary": self._last_summary,
                "provider": resp.provider,
                "model": resp.model,
                "latency_ms": resp.latency_ms,
                "decisions": logged,
            }

    def summary(self) -> dict[str, Any]:
        return {
            "mode": "shadow",
            "configured": bool(self.llm.describe().get("configured")),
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
            "debounce_s": self.cfg.debounce_s,
            "heartbeat_s": self.cfg.heartbeat_s,
            "min_interval_s": self.cfg.min_interval_s,
        }
