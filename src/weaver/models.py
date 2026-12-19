from dataclasses import dataclass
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


@dataclass(frozen=True)
class ScreenObservation:
    image: Image
    timestamp_ms: int
    target: Point | None = None
    cards: tuple[float, ...] = ()


@dataclass(frozen=True)
class DriftResult:
    calibration: CalibrationPoints
    center_shift_mm: float
    yaw_delta_deg: float
    drifted: bool
