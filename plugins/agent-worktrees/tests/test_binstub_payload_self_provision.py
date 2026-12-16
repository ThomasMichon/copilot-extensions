"""Guards for the POSIX binstub locating the installer of its own payload.

A binstub that still lives inside its plugin payload (a staged or repo-local
plugin with no ``installed-plugins`` copy and no recorded ``payload-dir``)
must self-provision from the ``scripts/install.sh`` beside it instead of
falling through to the PATH ``python`` last resort (exit 127).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
pytestmark = [
    pytest.mark.guard,
    pytest.mark.skipif(
        shutil.which("sh") is None or shutil.which("bash") is None,
        reason="POSIX sh and bash not available",
    ),
]
_SENTINELS = ("SNAPSHOT", "OWN", "MARKETPLACE", "DIRECT")


def _installer(root: Path, sentinel: str) -> None:
    """Write a stub installer that only reports which copy was selected."""
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "install.sh").write_text(
        f'#!/bin/sh\necho "{sentinel} $1"\nexit 0\n', encoding="utf-8"
    )


def _payload(root: Path, *, manifest: bool) -> Path:
    """Copy the POSIX front door into ``root/bin`` beside an OWN installer."""
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True)
    for name in ("agent-worktrees", "agent-worktrees-update-entry.sh"):
        shutil.copy2(PLUGIN / "bin" / name, bin_dir / name)
    if manifest:
        (root / "plugin.json").write_text("{}\n", encoding="utf-8")
    _installer(root, "OWN")
    return bin_dir / "agent-worktrees"


def _run(binstub: Path, home: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["AGENT_WORKTREES_NO_SELFPROVISION"] = ""
    for name in (
        "AGENT_RT_ROOT",
        "AGENT_WORKTREES_INTERNAL_REQUIRE_RUNTIME",
        "AGENT_WORKTREES_INTERNAL_SKIP_UPDATE_BOOTSTRAP",
    ):
        env.pop(name, None)
    return subprocess.run(
        ["sh", str(binstub), "--version"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def _selected(proc: subprocess.CompletedProcess[str]) -> list[str]:
    return [name for name in _SENTINELS if f"{name} provision" in proc.stderr]


def test_staged_payload_provisions_from_its_own_installer(tmp_path: Path) -> None:
    """The original failure: a payload staged inside a repository's git
    directory, on a host with an empty HOME, exited 127 from PATH python."""
    home = tmp_path / "home"
    home.mkdir()
    payload = (
        tmp_path / "work repo" / ".git" / "copilot-venue-plugins" / "marketplaces"
        / "example" / "snapshots" / "abc" / "plugins" / "agent-worktrees"
    )
    proc = _run(_payload(payload, manifest=True), home)

    assert _selected(proc) == ["OWN"], proc.stderr
    # The stub installer succeeds without creating a runtime, so the binstub
    # reports that explicitly instead of exec-ing PATH python.
    assert proc.returncode == 1, proc.stderr
    assert "provisioning reported success but no marker-resolved runtime" in proc.stderr


@pytest.mark.parametrize(
    ("snapshot", "manifest", "expected"),
    [
        pytest.param("valid", True, "SNAPSHOT", id="recorded-snapshot-wins"),
        pytest.param("stale", True, "OWN", id="stale-snapshot-falls-back-to-own"),
        pytest.param("absent", True, "OWN", id="own-wins-over-installed-plugins"),
        pytest.param("absent", False, "MARKETPLACE", id="published-copy-uses-installed"),
    ],
)
def test_installer_discovery_precedence(
    tmp_path: Path, snapshot: str, manifest: bool, expected: str
) -> None:
    home = tmp_path / "home"
    plugins = home / ".copilot" / "installed-plugins"
    _installer(plugins / "example" / "agent-worktrees", "MARKETPLACE")
    _installer(plugins / "_direct" / "Owner--repo--plugins-agent-worktrees", "DIRECT")
    runtime = home / ".agent-worktrees"
    runtime.mkdir(parents=True)
    if snapshot != "absent":
        selected = tmp_path / "snapshot"
        if snapshot == "valid":
            _installer(selected, "SNAPSHOT")
        (runtime / "payload-dir").write_text(selected.as_posix(), encoding="utf-8")

    proc = _run(_payload(tmp_path / "own", manifest=manifest), home)

    assert _selected(proc) == [expected], proc.stderr
