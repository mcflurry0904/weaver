from typing import Any, Literal
from uuid import uuid4

from pydantic import Field

from ..clients.camera import now_ms
from ..models import Contract, ExecutionMode


def identifier() -> str:
    return uuid4().hex


Status = Literal[
    "QUEUED",
    "RUNNING",
    "AWAITING_APPROVAL",
    "APPROVED",
    "COMPLETED",
    "FAILED",
    "REJECTED",
    "CANCELLED",
]
Decision = Literal["approve", "reject", "replan", "cancel"]


class MacroGoal(Contract):
    skill: str
    params: dict[str, Any] = Field(default_factory=dict)


class HitlDecision(Contract):
    step_id: str
    trace_id: str | None
    decision: Decision
    ts_ms: int = Field(default_factory=now_ms)


class MacroStep(Contract):
    step_id: str = Field(default_factory=identifier)
    phase: str
    description: str
    policy: Literal["target_grid", "feed_scroll"] | None = None
    risk: bool = False
    mock: bool = False
    status: Status = "QUEUED"
    trace_id: str | None = None
    intent: dict[str, Any] | None = None
    overlay_url: str | None = None
    duration_ms: int = 0
    error: str | None = None
    attempts: int = 0
    step_params: dict[str, Any] = Field(default_factory=dict)


class MacroRun(Contract):
    run_id: str = Field(default_factory=identifier)
    rack_id: str
    slot_id: str
    source: Literal["macro_manual"] = "macro_manual"
    execution_mode: ExecutionMode = "step_by_step"
    goal: MacroGoal
    label: str
    status: Status = "QUEUED"
    steps: list[MacroStep] = Field(min_length=1)
    decisions: list[HitlDecision] = Field(default_factory=list)
    completed: int = 0
    position: int = 0
    created_ms: int = Field(default_factory=now_ms)

    @property
    def current(self) -> MacroStep:
        return self.steps[min(self.completed, len(self.steps) - 1)]

    @property
    def active(self) -> bool:
        return self.status in {"QUEUED", "RUNNING", "AWAITING_APPROVAL", "APPROVED"}

    def transition(self, status: Status) -> None:
        self.current.status = self.status = status

    def summary(self) -> dict[str, Any]:
        return self.model_dump(exclude={"steps", "decisions"}) | {
            "total": len(self.steps),
            "step": self.current.model_dump(),
        }
