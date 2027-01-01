import pytest
from pydantic import TypeAdapter, ValidationError

from weaver.config import WeaverConfig, load_config, resolve_weaver_config_path
from weaver.models import ActionIntent, CalibrationPoints, Tap


def test_paths(tmp_path, monkeypatch):
    monkeypatch.delenv("WEAVER_CONFIG", raising=False)
    assert load_config().settle_ms == 120
    (tmp_path / "config").mkdir()
    path = tmp_path / "config" / "weaver.yaml"
    path.write_text("slot_id: custom")
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    assert resolve_weaver_config_path() == path
    monkeypatch.setenv("WEAVER_CONFIG", str(path))
    assert load_config().slot_id == "custom"
    assert load_config(preset="virtual").hand.fov_deg == 105
    with pytest.raises(ValueError):
        resolve_weaver_config_path(path, "virtual")
    with pytest.raises(ValueError):
        resolve_weaver_config_path(preset="../unsafe")
    with pytest.raises(FileNotFoundError):
        resolve_weaver_config_path(preset="missing")


@pytest.mark.parametrize(
    "data",
    [
        {"settle_ms": -1},
        {"miss_limit": 0},
        {"park_mm": [401, 3]},
        {"gateway_url": "bad"},
        {"junk": 1},
        {"references": {"pixel": [[1, 2]] * 4, "physical_mm": [[3, 4]] * 4}},
    ],
)
def test_invalid(data):
    with pytest.raises(ValidationError):
        WeaverConfig.model_validate(data)


def test_contracts():
    adapter = TypeAdapter(ActionIntent)
    tap = Tap(phone_id="a", pixel_xy=(2, 3))
    assert adapter.validate_json(tap.model_dump_json()) == tap
    with pytest.raises(ValidationError):
        Tap(phone_id="a", pixel_xy=(float("nan"), 2))
    with pytest.raises(ValidationError):
        CalibrationPoints(pixel=[(1, 2)] * 3, physical_mm=[(0, 0)] * 4)


def test_short_taps():
    assert load_config(preset="virtual").tap_dwell_ms is None
    assert WeaverConfig().tap_dwell_ms is None
    assert WeaverConfig(tap_dwell_ms=80).tap_dwell_ms == 80
    for ms in (59, 151, 1000):
        with pytest.raises(ValidationError):
            WeaverConfig(tap_dwell_ms=ms)


def test_sentry_ttl_and_scheduler_aliases():
    cfg = load_config(preset="virtual")
    assert cfg.sentry_recheck_ttl_sec == 20.0
    assert WeaverConfig(sentry_recheck_ttl_sec=0).sentry_recheck_ttl_sec == 0
    with pytest.raises(ValidationError):
        WeaverConfig(sentry_recheck_ttl_sec=-0.1)
    assert (cfg.scheduler.burst_actions_min, cfg.scheduler.burst_actions_max) == (4, 7)
    assert (cfg.scheduler.burst_min, cfg.scheduler.burst_max) == (4, 7)
    assert (cfg.scheduler.min_active, cfg.scheduler.max_active) == (2, 2)
    with pytest.raises(ValidationError):
        WeaverConfig.model_validate(
            {"scheduler": {"burst_actions_min": 7, "burst_actions_max": 4}}
        )
    with pytest.raises(ValidationError):
        WeaverConfig.model_validate(
            {"scheduler": {"cooldown_ms": 9000, "cooldown_max_ms": 8000}}
        )
    with pytest.raises(ValidationError):
        WeaverConfig.model_validate(
            {"scheduler": {"intra_burst_min_ms": 1000, "intra_burst_max_ms": 500}}
        )


def test_hand_mount_target_z_validation():
    from weaver.config import HandMount

    mount = HandMount(offset_mm=(0.0, 10.0, 50.0), fov_deg=60.0, plane_z_mm=10.0)
    assert mount.target_z_mm == 0.0
    WeaverConfig(
        hand=HandMount(offset_mm=(0.0, 10.0, 50.0), fov_deg=60.0, plane_z_mm=10.0, target_z_mm=13.0)
    )
    with pytest.raises(ValidationError):
        WeaverConfig(
            hand=HandMount(
                offset_mm=(0.0, 10.0, 13.0), fov_deg=60.0, plane_z_mm=10.0, target_z_mm=13.0
            )
        )
    with pytest.raises(ValidationError):
        WeaverConfig(
            hand=HandMount(
                offset_mm=(0.0, 10.0, 13.0), fov_deg=60.0, plane_z_mm=10.0, target_z_mm=20.0
            )
        )
