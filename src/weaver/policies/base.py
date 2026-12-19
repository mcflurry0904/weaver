from typing import Protocol

from ..models import ActionIntent, CameraFrame, ScreenObservation, Slot, Verification
from ..vision.analyzer import ScreenAnalyzer


class TaskPolicy(Protocol):
    def observe(
        self, analyzer: ScreenAnalyzer, frame: CameraFrame, slot: Slot
    ) -> ScreenObservation: ...
    def decide(self, obs: ScreenObservation, slot: Slot) -> ActionIntent | None: ...
    def verify(
        self, before: ScreenObservation, after: ScreenObservation
    ) -> Verification | bool: ...


class VisualPolicy:
    def observe(
        self, analyzer: ScreenAnalyzer, frame: CameraFrame, slot: Slot
    ) -> ScreenObservation:
        return analyzer.analyze(frame, slot)
