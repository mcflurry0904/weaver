import math
from typing import Any

import cv2
import numpy as np

from ..artifacts import Artifacts
from ..loop.brain import close_button
from ..models import (
    ActionIntent,
    CalibrationPoints,
    ScreenObservation,
    Slot,
    Swipe,
    Tap,
    Verification,
)
from ..policies.base import VisualPolicy
from ..vision.geometry import check_touch
from .models import MacroRun


class PendingReview(Exception):
    """预览完成，交还机柜。"""


class EngagePolicy(VisualPolicy):
    def decide(self, obs: ScreenObservation, slot: Slot) -> Tap | None:
        if not obs.cards:
            return None
        h, w = obs.image.shape[:2]
        row = min(obs.cards, key=lambda y: abs(y - h / 2))
        return Tap(phone_id=slot.slot_id, pixel_xy=obs.to_screen(slot, (w / 2, row + 20)))

    def verify(self, before: ScreenObservation, after: ScreenObservation) -> Verification:
        return Verification(
            bool(np.mean(cv2.absdiff(before.image, after.image) > 30) > 0.001), "card_changed"
        )


class Review:
    def __init__(self, run: MacroRun):
        self.run = run
        self.step = run.current
        self.approved = self.step.intent if run.status == "APPROVED" else None
        self.step.attempts += 1
        self.step.intent = None
        self.step.overlay_url = None
        self.step.error = None

    def check(self, intent: dict[str, Any], risk: str = "") -> None:
        self.step.intent = intent
        if self.approved is not None:
            if self.approved != intent:
                raise PendingReview("目标已变化，请重新确认")
            return
        if self.run.execution_mode == "step_by_step" or (
            self.run.execution_mode == "hitl_assisted"
            and (risk or self.step.risk or self.step.attempts > 1)
        ):
            raise PendingReview(risk)

    def simulate(self) -> bool:
        """按审批记录核验模拟流程，末步必须与已确认的联系人和草稿一致。"""
        params = self.run.goal.params
        phase = self.step.phase
        target = params["target"]
        action = dict(type=phase, target=target)
        if phase in {"compose", "send"}:
            action["text"] = params["text"]
        self.check(action)
        prior = self.run.steps[: self.run.completed]
        expected = {"find": [], "compose": ["find"], "send": ["find", "compose"], "like": ["find"]}
        if [s.phase for s in prior] != expected[phase]:
            return False
        return all(
            s.status == "COMPLETED"
            and s.intent
            and s.intent["target"] == target
            and (s.phase != "compose" or s.intent["text"] == params["text"])
            for s in prior
        )

    def preview(self, out: Artifacts, stage: str) -> None:
        self.step.overlay_url = f"/api/v1/traces/{out.trace}/artifacts/{out.index:02}-{stage}.png"

    def calibration(self, out: Artifacts, points: CalibrationPoints) -> None:
        self.preview(out, "sentry")
        self.check({"type": "recalibrate", "physical_mm": np.round(points.physical_mm, 2).tolist()})

    def plan(
        self, out: Artifacts, slot: Slot, obs: ScreenObservation, intent: ActionIntent | None
    ) -> ActionIntent:
        self.step.intent = None
        self.preview(out, "before")
        if close_button(obs.image):
            raise PendingReview("检测到意外弹窗，请处理后重算")
        if not isinstance(intent, Tap | Swipe):
            raise PendingReview("置信度不足，未发现可操作目标")
        check_touch(slot, intent)
        image = obs.image.copy()

        def point(xy: tuple[float, float]) -> tuple[int, int]:
            x, y = obs.from_screen(slot, xy)
            return round(x), round(y)

        color = (250, 100, 12)
        risk = ""
        if isinstance(intent, Tap):
            xy = point(intent.pixel_xy)
            cv2.circle(image, xy, 32, color, 2, cv2.LINE_AA)
            cv2.drawMarker(image, xy, color, markerSize=24, thickness=2)
            if math.dist(xy, (image.shape[1] / 2, image.shape[0] / 2)) > 50:
                risk = "目标偏离屏幕中央，需核对"
        else:
            if self.approved and self.approved.get("type") == "swipe":
                intent = intent.model_copy(update={"duration_ms": self.approved["duration_ms"]})
            cv2.arrowedLine(
                image,
                point(intent.start_px),
                point(intent.end_px),
                color,
                4,
                cv2.LINE_AA,
                tipLength=0.12,
            )
            if len(obs.cards) < 3:
                risk = "可见卡片较少，需核对"
        out.overlay("preview", image)
        self.preview(out, "preview")
        self.check(intent.model_dump(mode="json"), risk)
        return intent
