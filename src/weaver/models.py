from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Literal

import numpy as np
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict, Field, PositiveInt

Point = tuple[float, float]
Quad = tuple[Point, Point, Point, Point]
Image = NDArray[np.uint8]
Size = tuple[PositiveInt, PositiveInt]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class PowerReading(Contract):
    battery_pct: float | None = Field(default=None, ge=0, le=100)
    temp_c: float | None = None
    charging: bool = False
    fan_rpm: int | None = None


class PowerControlMode(StrEnum):
    AUTO = "auto"
    FORCE_ON = "force_on"
    FORCE_OFF = "force_off"


class SlotState(StrEnum):
    IDLE = "IDLE"
    ACTIVE_SESSION = "ACTIVE_SESSION"
    COOLDOWN = "COOLDOWN"
    CALIBRATION_DRIFT = "CALIBRATION_DRIFT"
    THERMAL_THROTTLE = "THERMAL_THROTTLE"
    PAUSED = "PAUSED"
    FAULTED = "FAULTED"


ExecutionMode = Literal["step_by_step", "hitl_assisted", "autonomous"]
ControlMode = Literal["patrol", "macro"]
TargetKind = Literal["web_mock", "magic_cloth", "real_app"]
RunMode = Literal["standby", "cruise", "autopilot"]


class SlotSnapshot(PowerReading):
    target_kind: TargetKind = "web_mock"
    cartridge_id: str = "target_grid"
    carrier_changed_ms: int | None = None
    cloth_provider_id: str | None = None
    cloth_backend: Literal["mock", "adb"] | None = None
    cloth_route: str | None = None
    cloth_seed: int | None = None
    cloth_params: dict[str, str] = Field(default_factory=dict)
    control_mode: ControlMode = "patrol"
    display_label: str = ""
    default_execution_mode: ExecutionMode = "step_by_step"
    slot_id: str
    state: SlotState = SlotState.IDLE
    power_mode: PowerControlMode = PowerControlMode.AUTO
    failures: int = 0
    calibration_failures: int = 0
    last_trace_id: str | None = None
    paused: bool = False
    hot: bool = False
    drift: bool = False
    faulted: bool = False
    cooldown_until_ms: int = 0
    completed: int = 0

    @property
    def patrol_enabled(self) -> bool:
        return self.control_mode == "patrol" and self.target_kind == "web_mock"


class CalibrationPoints(Contract):
    pixel: Quad
    physical_mm: Quad


class Slot(Contract):
    slot_id: str
    screen_resolution: Size
    calibration_points: CalibrationPoints
    safe_margin_mm: float = Field(ge=0)
    model_name: str | None = None


class Camera(Contract):
    cam_id: str
    role: str
    resolution: Size
    snapshot_url: str
    mjpeg_url: str


class Tap(Contract):
    type: Literal["tap"] = "tap"
    phone_id: str
    pixel_xy: Point
    bbox_px: tuple[float, float, float, float] | None = None
    dwell_ms: float | None = Field(default=None, ge=0)


class Swipe(Contract):
    type: Literal["swipe"] = "swipe"
    phone_id: str
    start_px: Point
    end_px: Point
    duration_ms: float | None = Field(default=None, gt=0)


class Move(Contract):
    type: Literal["move"] = "move"
    target_mm: Point


ActionIntent = Annotated[Tap | Swipe | Move, Field(discriminator="type")]


class Options(Contract):
    profile: str | None = Field(default=None, pattern=r"^[\w-]+$")
    seed: int | None = Field(default=None, ge=0)
    dry_run: bool = False
    include_plan: bool = False


@dataclass(frozen=True)
class CameraFrame:
    image: Image
    frame_id: int
    timestamp_ms: int
    gantry_mm: Point
    z_down: bool
    jpeg: bytes | None = None


@dataclass(frozen=True)
class ScreenObservation:
    image: Image
    timestamp_ms: int
    target: Point | None = None
    cards: tuple[float, ...] = ()

    def to_screen(self, slot: Slot, point: Point) -> Point:
        height, width = self.image.shape[:2]
        w, h = slot.screen_resolution
        return point[0] * w / width, point[1] * h / height

    def from_screen(self, slot: Slot, point: Point) -> Point:
        height, width = self.image.shape[:2]
        w, h = slot.screen_resolution
        return point[0] * width / w, point[1] * height / h


@dataclass(frozen=True)
class Verification:
    hit: bool
    signal: str
    roi: tuple[int, int, int, int] | None = None
    changed_pixels: int = 0
    shift_px: float | None = None

    def __bool__(self) -> bool:
        return self.hit


@dataclass(frozen=True)
class DriftResult:
    calibration: CalibrationPoints
    center_shift_mm: float
    yaw_delta_deg: float
    drifted: bool
