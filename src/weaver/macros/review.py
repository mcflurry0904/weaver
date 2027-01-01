import math
from typing import Any

import cv2
import numpy as np

from ..artifacts import Artifacts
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
from ..vision.popup import close_button
from .models import MacroRun


class PendingReview(Exception):
    """预览完成，交还机柜。"""


class EngagePolicy(VisualPolicy):
    def decide(self, obs: ScreenObservation, slot: Slot) -> Tap | None:
        if not obs.cards:
            return None
        h, w = obs.image.shape[:2]
        valid = [y for y in obs.cards if h * 0.16 <= y <= h * 0.84]
        candidates = valid or list(obs.cards)
        row = min(candidates, key=lambda y: abs(y - h / 2))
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
        self.risk = ""
        self.step.attempts += 1
        self.step.intent = None
        self.step.overlay_url = None
        self.step.error = None

    def check(self, intent: dict[str, Any], risk: str = "") -> None:
        self.risk = risk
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

    def preview(self, out: Artifacts, stage: str) -> None:
        self.step.overlay_url = f"/api/v1/traces/{out.trace}/artifacts/{out.index:02}-{stage}.png"

    def calibration(self, out: Artifacts, points: CalibrationPoints) -> None:
        self.preview(out, "preview")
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
        if (
            self.step.phase in {"whack", "vision_act"}
            and self.approved is not None
            and self.approved.get("type") == "tap"
            and isinstance(intent, Tap)
            and math.dist(self.approved["pixel_xy"], intent.pixel_xy) <= 40.0
        ):
            approved_xy = self.approved["pixel_xy"]
            intent = intent.model_copy(
                update={"pixel_xy": (float(approved_xy[0]), float(approved_xy[1]))}
            )
        check_touch(slot, intent)
        risk = ""
        if isinstance(intent, Tap):
            if self.step.phase == "tap":
                h, w = obs.image.shape[:2]
                if math.dist(obs.from_screen(slot, intent.pixel_xy), (w / 2, h / 2)) > 50:
                    risk = "目标偏离屏幕中央，需核对"
        else:
            if self.approved and self.approved.get("type") == "swipe":
                intent = intent.model_copy(update={"duration_ms": self.approved["duration_ms"]})
            if self.step.phase == "swipe" and len(obs.cards) < 3:
                risk = "可见卡片较少，需核对"
        out.preview(obs, slot, intent)
        self.preview(out, "preview")
        self.check(intent.model_dump(mode="json"), risk)
        return intent
