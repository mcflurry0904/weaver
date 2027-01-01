import sys

import pytest

from weaver import cli
from weaver.config import WeaverConfig, load_config


def test_standby_defaults(monkeypatch):
    monkeypatch.delenv("WEAVER_CONFIG", raising=False)
    monkeypatch.delenv("WEAVER_AUTOSTART", raising=False)
    assert not WeaverConfig().scheduler.autostart
    assert not load_config().scheduler.autostart
    assert not load_config(preset="virtual").scheduler.autostart


@pytest.mark.parametrize(
    ("yaml_value", "env", "flags", "expected"),
    [
        ("true", None, [], True),
        ("false", "1", [], True),
        ("false", "TRUE", [], True),
        ("true", "0", [], False),
        ("true", "false", [], False),
        ("false", "0", ["--autostart"], True),
        ("true", "1", ["--standby"], False),
        ("true", "invalid", ["--standby"], False),
    ],
)
def test_serve_startup_precedence(tmp_path, monkeypatch, yaml_value, env, flags, expected):
    path = tmp_path / "startup.yaml"
    path.write_text(f"scheduler:\n  autostart: {yaml_value}\n  seed: 42\n", encoding="utf8")
    if env is None:
        monkeypatch.delenv("WEAVER_AUTOSTART", raising=False)
    else:
        monkeypatch.setenv("WEAVER_AUTOSTART", env)
    seen = []
    monkeypatch.setattr(sys, "argv", ["weaver", "serve", "--config", str(path), *flags])
    monkeypatch.setattr(cli, "create_app", seen.append)
    monkeypatch.setattr(cli.uvicorn, "run", lambda *a, **kw: None)
    cli.main()
    (cfg,) = seen
    assert cfg.scheduler.autostart is expected
    assert cfg.scheduler.seed == 42


def test_bad_startup_arguments(monkeypatch):
    monkeypatch.setenv("WEAVER_AUTOSTART", "maybe")
    with pytest.raises(ValueError, match="WEAVER_AUTOSTART"):
        load_config(preset="virtual")
    monkeypatch.delenv("WEAVER_AUTOSTART")
    monkeypatch.setattr(sys, "argv", ["weaver", "serve", "--standby", "--autostart"])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
