from pathlib import Path

import pytest
import yaml

from agent_bridge.__main__ import build_parser
from agent_bridge.config import load_config, write_default_config
from agent_bridge.models import ServiceConfig

_STANZA = {
    "endpoint": "https://hub.example.test/federation",
    "spoke_id": "test-spoke",
    "token_command": ["credential-owner", "--entry", "example/spoke"],
}


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    source, config = tmp_path / "spoke.yaml", tmp_path / "config.yaml"
    source.write_text(yaml.safe_dump(_STANZA), encoding="utf-8")
    config.write_text("bind: 127.0.0.1\nunknown_operator_setting: retained\n", encoding="utf-8")
    return source, config


def _invoke(source: Path, *flags: str) -> None:
    args = build_parser().parse_args(["config", "federation", "--file", str(source), *flags])
    args.func(args)


def test_preview_install_and_remove_are_local_and_preserve_unrelated_state(
    paths: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    source, config = paths
    before = config.read_bytes()
    _invoke(source)
    assert "would-enroll" in capsys.readouterr().out
    assert config.read_bytes() == before

    _invoke(source, "--apply")
    effective = load_config(strict=True).federation
    assert effective and effective.is_active and effective.spoke_id == "test-spoke"
    data = yaml.safe_load(config.read_bytes())
    assert data["unknown_operator_setting"] == "retained"
    assert data["federation"]["token_command"] == _STANZA["token_command"]
    assert not ({"token", "token_env"} & data["federation"].keys())
    assert "example/spoke" not in capsys.readouterr().out
    applied = config.read_bytes()
    _invoke(source, "--apply")
    assert config.read_bytes() == applied

    _invoke(source, "--apply", "--remove")
    assert load_config(strict=True).federation is None
    assert "unknown_operator_setting: retained" in config.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "changes",
    [
        {"endpoint": "http://hub.example.test"},
        {"endpoint": "https://user:fixture-value@hub.example.test"},
        {"token": "fixture-value"},
        {"token_env": "EXAMPLE"},
        {"token_command": "credential-owner"},
        {"spoke_id": "   "},
    ],
)
def test_refuses_unsafe_source_without_changing_machine_config(
    paths: tuple[Path, Path], changes: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    source, config = paths
    before = config.read_bytes()
    source.write_text(yaml.safe_dump({**_STANZA, **changes}), encoding="utf-8")
    with pytest.raises(SystemExit, match="1"):
        _invoke(source, "--apply")
    assert config.read_bytes() == before
    assert "fixture-value" not in capsys.readouterr().err


@pytest.mark.parametrize("layout", ["native", "empty", "comment", "null"])
def test_enrolls_and_removes_with_canonical_empty_config_forms(
    paths: tuple[Path, Path], layout: str
) -> None:
    source, config = paths
    alternatives = {"empty": "", "comment": "# Host configuration\n", "null": "null\n"}
    if layout == "native":
        config.unlink()
        write_default_config(ServiceConfig())
    else:
        config.write_text(alternatives[layout], encoding="utf-8")
    _invoke(source, "--apply")
    assert load_config(strict=True).federation is not None
    _invoke(source, "--apply", "--remove")
    assert load_config(strict=True).federation is None


@pytest.mark.parametrize("flags", [("--apply",), ("--apply", "--remove")])
def test_refuses_to_change_another_enrollment(
    paths: tuple[Path, Path], flags: tuple[str, ...]
) -> None:
    source, config = paths
    _invoke(source, "--apply")
    before = config.read_bytes()
    source.write_text(yaml.safe_dump({**_STANZA, "spoke_id": "other"}), encoding="utf-8")
    with pytest.raises(SystemExit, match="1"):
        _invoke(source, *flags)
    assert config.read_bytes() == before


@pytest.mark.parametrize("flag", ["--dry-run", "-n"])
def test_explicit_dry_run_never_removes_enrollment(paths: tuple[Path, Path], flag: str) -> None:
    source, config = paths
    _invoke(source, "--apply")
    before = config.read_bytes()
    _invoke(source, "--remove", flag)
    assert config.read_bytes() == before
    with pytest.raises(SystemExit, match="2"):
        _invoke(source, "--apply", flag)
    assert config.read_bytes() == before
