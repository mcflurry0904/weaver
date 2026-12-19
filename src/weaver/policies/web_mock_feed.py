from ..models import ScreenObservation, Slot, Swipe, Verification
from .base import VisualPolicy


class FeedPolicy(VisualPolicy):
    def decide(self, obs: ScreenObservation, slot: Slot) -> Swipe | None:
        if len(obs.cards) < 2:
            return None
        w, h = slot.screen_resolution
        # Omit explicit duration: the planner clamps its profile to feasible segment speeds.
        return Swipe(
            phone_id=slot.slot_id,
            start_px=(w * 0.6, h * 0.65),
            end_px=(w * 0.6, h * 0.35),
        )

    def verify(self, before: ScreenObservation, after: ScreenObservation) -> Verification:
        # Upward 240 canvas px gesture, headings repeat every 140 px.
        shifts = [a - b for a in before.cards for b in after.cards if 50 < a - b < 125]
        for d in shifts:
            cluster = [s for s in shifts if abs(d - s) < 5]
            if len(cluster) >= 2:
                return Verification(True, "card_phase", shift_px=sum(cluster) / len(cluster))
        return Verification(False, "no_scroll")
