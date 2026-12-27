"""Fail-closed controls for the opt-in Agent MCP installer portfolio."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

SPEC = importlib.util.spec_from_file_location(
    "check_mcp_legacy_footprint", Path(__file__).with_name("check-mcp-legacy-footprint.py"),
)
assert SPEC is not None and SPEC.loader is not None
TOOL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(TOOL)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux portfolio admission")
def test_bare_host_refuses_before_starting_installer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    real_is_file = Path.is_file

    def is_file(path: Path) -> bool:
        return str(path) not in {"/.dockerenv", "/run/.containerenv"} and real_is_file(path)

    monkeypatch.setattr(Path, "is_file", is_file)
    monkeypatch.setattr(TOOL, "qualify", lambda *_: pytest.fail("bare host reached the installer"))
    assert TOOL.main([str(tmp_path), "--scratch", str(tmp_path)]) == 1
    assert "disposable Linux container is required" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("settled", [False, True])
@pytest.mark.parametrize("interrupt", [False, True])
def test_interrupted_installer_only_removes_fixture_after_child_settlement(
    tmp_path: Path, settled: bool, interrupt: bool,
) -> None:
    def fail(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        if settled:
            options["on_settled"]()
        if interrupt:
            raise KeyboardInterrupt
        raise subprocess.TimeoutExpired(command, 120)

    original = KeyboardInterrupt if interrupt else subprocess.TimeoutExpired
    expected = original if settled else TOOL.FixtureUnsettled
    with pytest.raises(expected), TOOL.fixture_directory(tmp_path) as directory:
        (directory / "control").touch()
        TOOL.run_installer(fail, ["fixture-installer"], {}, directory, "install")
    assert (tmp_path != directory and directory.exists()) is not settled


def test_uninstall_cannot_drop_an_observed_coordination_entry(tmp_path: Path) -> None:
    lock = tmp_path / ".install.lock"
    lock.write_bytes(b"fixture lock")
    controls = TOOL.preserved_controls(tmp_path, {".install.lock", ".not-observed"})
    TOOL.verify_preserved_controls(tmp_path, controls)
    lock.unlink()
    with pytest.raises(ValueError, match="removed or changed an observed coordination entry"):
        TOOL.verify_preserved_controls(tmp_path, controls)
