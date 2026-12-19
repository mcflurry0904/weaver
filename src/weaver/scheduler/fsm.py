from ..models import SlotSnapshot, SlotState


class SlotStateMachine:
    """Keep independent inhibits so cooling never resumes a paused or faulted slot."""

    def __init__(self, snapshot: SlotSnapshot, limit: int = 3):
        if limit < 1:
            raise ValueError("失败上限应为正数")
        self.data = snapshot
        self.limit = limit
        self.active = False
        self.refresh(0)

    @property
    def blocked(self) -> bool:
        s = self.data
        return s.paused or s.hot or s.faulted

    def refresh(self, now: int) -> SlotState:
        s = self.data
        if self.blocked or s.drift or now < s.cooldown_until_ms:
            self.active = False
        if s.faulted:
            s.state = SlotState.FAULTED
        elif s.hot:
            s.state = SlotState.THERMAL_THROTTLE
        elif s.paused:
            s.state = SlotState.PAUSED
        elif s.drift:
            s.state = SlotState.CALIBRATION_DRIFT
        elif now < s.cooldown_until_ms:
            s.state = SlotState.COOLDOWN
        elif self.active:
            s.state = SlotState.ACTIVE_SESSION
        else:
            s.state = SlotState.IDLE
        return s.state

    def pause(self, value: bool, now: int) -> None:
        self.data.paused = value
        self.refresh(now)

    def thermal(self, value: bool, now: int) -> None:
        self.data.hot = value
        self.refresh(now)

    def mark_drift(self, now: int) -> None:
        self.data.drift = True
        self.refresh(now)

    def cooldown(self, until: int, now: int) -> None:
        self.data.cooldown_until_ms = until
        self.active = False
        self.refresh(now)

    def finish(self, success: bool, now: int, *, calibration: bool = False) -> None:
        s = self.data
        if calibration:
            s.drift = not success
            s.calibration_failures = 0 if success else s.calibration_failures + 1
            if success:
                s.faulted = False
                s.cooldown_until_ms = 0
            elif s.calibration_failures >= self.limit:
                s.faulted = True
        elif success:
            s.completed += 1
        s.failures = 0 if success else s.failures + 1
        if not calibration and s.failures >= self.limit:
            s.faulted = True
        self.refresh(now)
