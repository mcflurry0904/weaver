import os
import re
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import urlsplit

import numpy as np
import yaml
from pydantic import AliasChoices, Field, PositiveFloat, PositiveInt, model_validator

from .models import CalibrationPoints, Contract, Point


class HandMount(Contract):
    offset_mm: tuple[float, float, PositiveFloat]
    fov_deg: float = Field(gt=0, lt=180)
    plane_z_mm: float = Field(ge=0)
    target_z_mm: float = Field(default=0.0, ge=0)
    target_offset_mm: tuple[float, float] = (0.0, 0.0)
    hover_dx_mm: float = 0
    hover_dy_mm: float = 0


class SchedulerConfig(Contract):
    autostart: bool = False
    min_active: PositiveInt = 2
    max_active: PositiveInt = 2
    burst_min: PositiveInt = Field(
        default=4, validation_alias=AliasChoices("burst_min", "burst_actions_min")
    )
    burst_max: PositiveInt = Field(
        default=7, validation_alias=AliasChoices("burst_max", "burst_actions_max")
    )
    cooldown_ms: PositiveInt = 8000
    cooldown_max_ms: PositiveInt | None = None
    switch_floor_ms: PositiveInt = 520
    rapid_mm_s: PositiveFloat = 300
    jitter_ms: PositiveInt = 3200
    intra_burst_median_ms: float = Field(default=650.0, ge=0)
    intra_burst_sigma: float = Field(default=0.42, ge=0, le=2.0)
    intra_burst_min_ms: float = Field(default=280.0, ge=0)
    intra_burst_max_ms: float = Field(default=1850.0, ge=0)
    max_intent_age_ms: PositiveInt = 2000
    max_calibration_failures: PositiveInt = 3
    seed: int | None = None
    motion_profile: str | None = Field(default=None, pattern=r"^[\w-]+$")
    policies: dict[str, Literal["target_grid", "feed_scroll"]] = Field(default_factory=dict)

    @property
    def burst_actions_min(self) -> int:
        return self.burst_min

    @property
    def burst_actions_max(self) -> int:
        return self.burst_max

    @model_validator(mode="after")
    def bounds(self) -> Self:
        if self.min_active > self.max_active or self.burst_min > self.burst_max:
            raise ValueError("invalid scheduler range")
        if self.cooldown_max_ms is not None and self.cooldown_max_ms < self.cooldown_ms:
            raise ValueError("invalid cooldown range")
        if self.intra_burst_min_ms > self.intra_burst_max_ms:
            raise ValueError("invalid intra_burst range")
        return self


class PowerConfig(Contract):
    start_pct: float = Field(default=30, ge=0, le=100)
    stop_pct: float = Field(default=80, ge=0, le=100)
    manual_charge_cutoff_pct: float = Field(default=95.0, gt=0, le=100)
    max_concurrent_charging: PositiveInt = 2
    temp_high_c: float = 42
    temp_recover_c: float = 36
    poll_s: PositiveFloat = 10

    @model_validator(mode="after")
    def hysteresis(self) -> Self:
        if self.start_pct >= self.stop_pct or self.temp_recover_c >= self.temp_high_c:
            raise ValueError("invalid hysteresis")
        return self


class BreakerConfig(Contract):
    max_reset_attempts: int = Field(default=2, ge=0, le=2)
    backoff_ms: PositiveInt = 1000
    reconnect_ms: PositiveInt = 1000


class StorageConfig(Contract):
    path: Path = Path("artifacts/weaver.db")


class ApiConfig(Contract):
    host: str = "127.0.0.1"
    port: int = Field(default=8790, ge=1, le=65535)


LLMProtocol = Literal["openai_compatible", "anthropic", "gemini", "mock"]
LLMStructuredOutput = Literal["json_schema", "json_object", "prompt"]
LLMRole = Literal["router", "planner", "vision"]


class LLMCapabilities(Contract):
    vision: bool = False
    tools: bool = True
    structured_output: LLMStructuredOutput = "json_object"


class LLMProviderConfig(Contract):
    protocol: LLMProtocol = "openai_compatible"
    base_url: str = ""
    api_key_env: str | None = None
    timeout_s: PositiveFloat = 30.0
    headers: dict[str, str] = Field(default_factory=dict)
    extra_body: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_url(self) -> Self:
        if self.protocol == "mock":
            return self
        url = urlsplit(self.base_url)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None:
            raise ValueError("invalid llm provider base_url")
        if self.api_key_env is not None and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.api_key_env):
            raise ValueError("invalid api_key_env name")
        return self


class LLMModelConfig(Contract):
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    capabilities: LLMCapabilities = Field(default_factory=LLMCapabilities)
    max_tokens: PositiveInt = 1024
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    extra_body: dict[str, Any] = Field(default_factory=dict)


class LLMRoutingConfig(Contract):
    router: list[str] = Field(default_factory=list)
    planner: list[str] = Field(default_factory=list)
    vision: list[str] = Field(default_factory=list)


class LLMConfig(Contract):
    providers: dict[str, LLMProviderConfig] = Field(default_factory=dict)
    models: dict[str, LLMModelConfig] = Field(default_factory=dict)
    routing: LLMRoutingConfig = Field(default_factory=LLMRoutingConfig)

    @model_validator(mode="after")
    def validate_refs(self) -> Self:
        for alias, model in self.models.items():
            if model.provider not in self.providers:
                raise ValueError(f"llm model {alias!r} references unknown provider {model.provider!r}")
        for role in ("router", "planner", "vision"):
            for alias in getattr(self.routing, role):
                if alias not in self.models:
                    raise ValueError(f"llm routing.{role} references unknown model {alias!r}")
        return self


class BrainConfig(Contract):
    debounce_s: PositiveFloat = 1.5
    heartbeat_s: PositiveFloat = 45.0
    min_interval_s: float = Field(default=5.0, ge=0.0)
    max_decisions_per_tick: PositiveInt = Field(default=3, le=5)
    max_actions_per_tick: PositiveInt = Field(default=2, le=5)
    human_yield_s: float = Field(default=60.0, ge=0.0)
    auto_tune_cooldown_s: float = Field(default=600.0, ge=0.0)
    max_inspect_rounds: int = Field(default=1, ge=0, le=2)


class WeaverConfig(Contract):
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    power_thermal: PowerConfig = Field(default_factory=PowerConfig)
    circuit_breaker: BreakerConfig = Field(default_factory=BreakerConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    brain: BrainConfig = Field(default_factory=BrainConfig)
    arena_url: str | None = None
    gateway_url: str = "http://127.0.0.1:8760"
    rack_id: str = Field(default="rack_01", pattern=r"^[\w-]+$")
    slot_id: str = Field(default="phone_01", pattern=r"^[\w-]+$")
    policy: Literal["target_grid", "feed_scroll"] = "target_grid"
    settle_ms: int = Field(default=120, ge=0)
    frame_timeout_s: PositiveFloat = 4
    max_age_ms: PositiveInt = 650
    poll_ms: PositiveInt = 35
    busy_retries: int = Field(default=2, ge=0, le=10)
    backoff_ms: PositiveInt = 150
    sentry_hz: float = Field(default=2, ge=1, le=2)
    sentry_recheck_ttl_sec: float = Field(default=20.0, ge=0)
    beam_margin_mm: float = Field(default=20, ge=0)
    beam_projection: tuple[PositiveFloat, float] = (1, 0)
    diff_threshold: PositiveFloat = 5
    hit_threshold: PositiveFloat = 2
    tap_dwell_ms: int | None = Field(default=None, ge=60, le=150)
    miss_limit: PositiveInt = 2
    center_limit_mm: PositiveFloat = 2
    angle_limit_deg: PositiveFloat = 1.5
    max_auto_yaw_deg: float = Field(default=15.0, gt=0, lt=45)
    top_marker_px: dict[str, Point] = Field(default_factory=dict)
    area_tolerance: float = Field(default=0.12, gt=0, lt=1)
    aspect_tolerance: float = Field(default=0.10, gt=0, lt=1)
    workspace_mm: tuple[PositiveFloat, PositiveFloat] = (400, 400)
    park_mm: Point = (0, 0)
    anchor_slots: tuple[str, ...] = Field(default=(), max_length=4)
    references: CalibrationPoints | None = None
    bezel_mm: float = Field(default=0, ge=0)
    hand: HandMount | None = None
    artifacts: Path = Path("artifacts")

    @model_validator(mode="after")
    def validate_geometry(self) -> Self:
        url = urlsplit(self.gateway_url)
        if (
            url.username is not None
            or url.port == 0
            or url.scheme not in {"http", "https"}
            or not url.hostname
            or url.query
            or url.fragment
        ):
            raise ValueError("invalid gateway_url")
        if self.arena_url is not None:
            aurl = urlsplit(self.arena_url)
            if (
                aurl.username is not None
                or aurl.port == 0
                or aurl.scheme not in {"http", "https"}
                or not aurl.hostname
                or aurl.query
                or aurl.fragment
            ):
                raise ValueError("invalid arena_url")
        if self.hand and (
            self.hand.offset_mm[2] <= self.hand.plane_z_mm
            or self.hand.offset_mm[2] <= self.hand.target_z_mm
        ):
            raise ValueError("hand must be above the screen")
        if any(
            v < 0 or v > limit for v, limit in zip(self.park_mm, self.workspace_mm, strict=True)
        ):
            raise ValueError("park_mm outside workspace")
        if self.references:
            for corners in (self.references.pixel, self.references.physical_mm):
                pts = np.array(corners)
                edges = np.roll(pts, -1, axis=0) - pts
                if np.any(
                    np.linalg.det(np.stack([edges, np.roll(edges, -1, axis=0)], axis=1)) <= 0
                ):
                    raise ValueError("expected convex clockwise references")
        return self


def resolve_weaver_config_path(config: Path | None = None, preset: str | None = None) -> Path:
    if config and preset:
        raise ValueError("choose --config or --preset")
    if preset and not re.fullmatch(r"[\w-]+", preset):
        raise ValueError("invalid preset")
    if config or (not preset and os.getenv("WEAVER_CONFIG")):
        return (config or Path(os.environ["WEAVER_CONFIG"])).expanduser().resolve(strict=True)
    relative = Path("config") / (f"presets/{preset}.yaml" if preset else "weaver.yaml")
    for root in (Path.cwd(), *Path.cwd().parents, Path(__file__).resolve().parents[2]):
        if (root / relative).is_file():
            return root / relative
    raise FileNotFoundError(relative)


def load_config(
    config: Path | None = None, preset: str | None = None, *, autostart: bool | None = None
) -> WeaverConfig:
    path = resolve_weaver_config_path(config, preset)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("配置文件需要键值映射")
    if autostart is None and "WEAVER_AUTOSTART" in os.environ:
        value = os.environ["WEAVER_AUTOSTART"].strip().lower()
        if value not in {"1", "true", "0", "false"}:
            raise ValueError("WEAVER_AUTOSTART 仅支持 1、true、0 或 false")
        autostart = value in {"1", "true"}
    if autostart is not None:
        scheduler = data.setdefault("scheduler", {})
        if not isinstance(scheduler, dict):
            raise ValueError("scheduler 需要键值映射")
        scheduler["autostart"] = autostart
    if port := os.getenv("WEAVER_API_PORT"):
        data.setdefault("api", {})["port"] = port
    if url := os.getenv("LOOM_GATEWAY_URL"):
        data["gateway_url"] = url.rstrip("/")
    if arena := os.getenv("WEAVER_ARENA_URL"):
        data["arena_url"] = arena.rstrip("/")
    llm_data = data.get("llm")
    has_providers = isinstance(llm_data, dict) and bool(llm_data.get("providers"))
    base_url = os.getenv("WEAVER_LLM_BASE_URL", "").strip()
    model_id = os.getenv("WEAVER_LLM_MODEL", "").strip()
    if not has_providers and base_url and model_id:
        protocol = os.getenv("WEAVER_LLM_PROTOCOL", "openai_compatible").strip()
        key_env_raw = os.getenv("WEAVER_LLM_API_KEY_ENV", "WEAVER_LLM_API_KEY").strip()
        api_key_env: str | None = key_env_raw if key_env_raw and key_env_raw.lower() != "none" else None
        vision_flag = os.getenv("WEAVER_LLM_VISION", "0").strip().lower() in {"1", "true"}
        tools_flag = os.getenv("WEAVER_LLM_TOOLS", "1").strip().lower() in {"1", "true"}
        data["llm"] = {
            "providers": {
                "default": {
                    "protocol": protocol,
                    "base_url": base_url.rstrip("/"),
                    "api_key_env": api_key_env,
                }
            },
            "models": {
                "default": {
                    "provider": "default",
                    "model": model_id,
                    "capabilities": {
                        "vision": vision_flag,
                        "tools": tools_flag,
                        "structured_output": "json_object",
                    },
                }
            },
            "routing": {
                "router": ["default"],
                "planner": ["default"],
                "vision": ["default"] if vision_flag else [],
            },
        }
    return WeaverConfig.model_validate(data)
