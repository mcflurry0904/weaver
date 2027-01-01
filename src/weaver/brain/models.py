from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import Field

from ..models import Contract, ExecutionMode

DecisionKind = Literal[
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
]

MissionStatus = Literal["ACTIVE", "COMPLETED", "STOPPED"]
ProposalStatus = Literal["PENDING", "APPROVED", "REJECTED", "EXPIRED", "FAILED"]
ProposalKind = Literal["mount_cloth", "unmount_cloth", "stop_mission", "resume_slot"]

FORBIDDEN_TERMS: tuple[str, ...] = (
    "✨",
    "置信度",
    "让我",
    "我来",
    "我建议",
    "我认为",
    "我觉得",
    "助手",
    "智能体",
    "思考过程",
    "推理链",
)

_FORBIDDEN_WORD_RE = re.compile(r"\b(AI|Agent|HITL)\b", re.IGNORECASE)
_FORBIDDEN_CN_RE = re.compile("|".join(re.escape(t) for t in FORBIDDEN_TERMS))
_PERCENT_HINT_RE = re.compile(
    r"(?:置信度|confidence|概率|把握)\s*[:：=]?\s*\d{1,3}\s*%?", re.IGNORECASE
)
_MULTI_WS_RE = re.compile(r"\s+")


def clean_ops_text(text: str, *, max_len: int = 120, fallback: str = "") -> str:
    """规范化为单行运维日志语气，剥离第一人称、营销表情和禁词。"""
    if not text:
        return fallback
    cleaned = text.replace("\r", " ").replace("\n", " ").replace("`", "")
    cleaned = _PERCENT_HINT_RE.sub("", cleaned)
    cleaned = _FORBIDDEN_WORD_RE.sub("", cleaned)
    cleaned = _FORBIDDEN_CN_RE.sub("", cleaned)
    cleaned = _MULTI_WS_RE.sub(" ", cleaned).strip(" ,;:，；：。")
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned or fallback


class MissionSpec(Contract):
    title: str = Field(min_length=1, max_length=64)
    slots: list[str] = Field(default_factory=list, max_length=16)
    duration_min: int = Field(default=30, ge=1, le=240)
    allowed_cloths: list[str] = Field(default_factory=list, max_length=16)
    max_arena_score: float | None = Field(default=None, ge=0.0, le=100.0)
    notes: str = Field(default="", max_length=160)


class Mission(Contract):
    mission_id: str
    rack_id: str
    status: MissionStatus
    created_ms: int
    updated_ms: int
    expires_ms: int
    spec: MissionSpec
    stopped_reason: str | None = None

    def to_store_data(self) -> dict[str, Any]:
        return {
            "created_ms": self.created_ms,
            "expires_ms": self.expires_ms,
            "spec": self.spec.model_dump(mode="json"),
            "stopped_reason": self.stopped_reason,
        }


class ShadowDecisionItem(Contract):
    kind: DecisionKind = "observe"
    slot_id: str | None = None
    action: str = Field(min_length=1, max_length=80)
    reason: str = Field(min_length=1, max_length=140)
    params: dict[str, Any] = Field(default_factory=dict)


class BrainProposal(Contract):
    proposal_id: str
    ts_ms: int
    rack_id: str
    slot_id: str | None = None
    status: ProposalStatus
    kind: ProposalKind
    summary: str
    reason: str
    data: dict[str, Any] = Field(default_factory=dict)


class InspectResult(Contract):
    slot_id: str
    vision_used: bool
    summary: str
    frame_source: str = "telemetry"
    provider: str = ""
    model: str = ""
    latency_ms: float = 0.0


class VlmReviewResult(Contract):
    run_id: str
    slot_id: str
    verdict: Literal["ok", "warn", "uncertain"]
    note: str
    provider: str = ""
    model: str = ""
    latency_ms: float = 0.0


class ShadowTickOutput(Contract):
    summary: str = Field(default="状态正常", max_length=120)
    decisions: list[ShadowDecisionItem] = Field(default_factory=list, max_length=5)


class ParseMacroDraft(Contract):
    slot_id: str
    skill: str
    params: dict[str, Any] = Field(default_factory=dict)
    execution_mode: ExecutionMode | None = None
    summary: str = ""


class ParseMissionDraft(Contract):
    spec: MissionSpec
    summary: str = ""


class ParseResult(Contract):
    kind: Literal["macro", "mission"]
    macro: ParseMacroDraft | None = None
    mission: ParseMissionDraft | None = None
    provider: str = ""
    model: str = ""
    latency_ms: float = 0.0
