from ..models import ScreenObservation, Slot, Swipe
from .base import VisualPolicy


class FeedPolicy(VisualPolicy):
    def decide(self, obs: ScreenObservation, slot: Slot) -> Swipe | None:
        if len(obs.cards) < 2:
            return None
        w, h = slot.screen_resolution
        return Swipe(
            phone_id=slot.slot_id,
            start_px=(w * 0.6, h * 0.65),
            end_px=(w * 0.6, h * 0.35),
            duration_ms=420,
        )

    def verify(self, before: ScreenObservation, after: ScreenObservation) -> bool:
        # Upward 240 canvas px gesture, headings repeat every 140 px.
        shifts = [a - b for a in before.cards for b in after.cards if 65 < a - b < 135]
        return any(sum(abs(d - other) < 5 for other in shifts) >= 2 for d in shifts)
