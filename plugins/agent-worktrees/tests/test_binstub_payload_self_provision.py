"""Guards for the POSIX binstub's first-use installer selection contract.

Without a runtime, the binstub provisions only from the host's recorded
snapshot (``~/.agent-worktrees/payload-dir``) or an installed plugin. A stale
or unreadable recorded snapshot fails closed (exit 126); a host with no
installer fails fast with guidance (exit 127). Neither falls through to PATH
``python``, which is reserved for the explicit opt-out.
"""

from __future__ import annotations

import os
import shutil
import stat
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
_GUIDANCE = "run explicit bootstrap or '<repo> update'."


def _installer(root: Path, sentinel: str) -> None:
    """Write a stub installer that only reports which copy was selected."""
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "install.sh").write_text(
        f'#!/bin/sh\necho "{sentinel} $1"\nexit 0\n', encoding="utf-8"
    )


def _payload(root: Path) -> Path:
    """Copy the POSIX front door into a payload that carries its own installer."""
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True)
    for name in ("agent-worktrees", "agent-worktrees-update-entry.sh"):
        shutil.copy2(PLUGIN / "bin" / name, bin_dir / name)
    (root / "plugin.json").write_text("{}\n", encoding="utf-8")
    _installer(root, "OWN")
    return bin_dir / "agent-worktrees"


def _home(tmp_path: Path, *, installed: bool) -> Path:
    home = tmp_path / "home"
    (home / ".agent-worktrees").mkdir(parents=True)
    if installed:
        plugins = home / ".copilot" / "installed-plugins"
        _installer(plugins / "example" / "agent-worktrees", "MARKETPLACE")
        _installer(plugins / "_direct" / "Owner--repo--plugins-agent-worktrees", "DIRECT")
    return home


def _run(
    tmp_path: Path, binstub: Path, home: Path, *, opt_out: str = ""
) -> subprocess.CompletedProcess[str]:
    """Run the binstub with a fake PATH ``python`` that reports any fallthrough."""
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir(exist_ok=True)
    python = fake_bin / "python"
    python.write_text('#!/bin/sh\necho "PYTHON $*"\n', encoding="utf-8")
    python.chmod(python.stat().st_mode | stat.S_IEXEC)
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
    env["AGENT_WORKTREES_NO_SELFPROVISION"] = opt_out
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


def _fell_through(proc: subprocess.CompletedProcess[str]) -> bool:
    return "PYTHON " in proc.stdout + proc.stderr


def test_staged_payload_without_installer_fails_fast_with_guidance(tmp_path: Path) -> None:
    """A payload staged inside a repository's git directory never provisions
    from its own installer and never reaches PATH python."""
    payload = (
        tmp_path / "work repo" / ".git" / "copilot-venue-plugins" / "marketplaces"
        / "example" / "snapshots" / "abc" / "plugins" / "agent-worktrees"
    )
    proc = _run(tmp_path, _payload(payload), _home(tmp_path, installed=False))

    assert proc.returncode == 127, proc.stderr
    assert "no installed plugin installer was found" in proc.stderr
    assert _GUIDANCE in proc.stderr
    assert _selected(proc) == [], proc.stderr
    assert not _fell_through(proc), proc.stdout


@pytest.mark.parametrize(
    ("pointer", "message"),
    [
        pytest.param("missing", "selected snapshot installer is unavailable", id="missing-dir"),
        pytest.param("bare", "selected snapshot installer is unavailable", id="no-installer"),
        pytest.param("empty", "selected snapshot is unreadable", id="empty-file"),
        pytest.param("directory", "selected snapshot is unreadable", id="unreadable"),
    ],
)
def test_unusable_recorded_snapshot_fails_closed(
    tmp_path: Path, pointer: str, message: str
) -> None:
    home = _home(tmp_path, installed=True)
    record = home / ".agent-worktrees" / "payload-dir"
    snapshot = tmp_path / "snapshot"
    if pointer == "directory":
        record.mkdir()
    elif pointer == "empty":
        record.write_text("", encoding="utf-8")
    else:
        if pointer == "bare":
            snapshot.mkdir()
        record.write_text(snapshot.as_posix() + "\n", encoding="utf-8")

    proc = _run(tmp_path, _payload(tmp_path / "own"), home)

    assert proc.returncode == 126, proc.stderr
    assert f"{message}; {_GUIDANCE}" in proc.stderr
    assert _selected(proc) == [], proc.stderr
    assert not _fell_through(proc), proc.stdout


@pytest.mark.parametrize(
    ("recorded", "expected"),
    [
        pytest.param(True, "SNAPSHOT", id="recorded-snapshot-wins"),
        pytest.param(False, "MARKETPLACE", id="installed-plugin-without-record"),
    ],
)
def test_available_installer_is_selected(tmp_path: Path, recorded: bool, expected: str) -> None:
    home = _home(tmp_path, installed=True)
    if recorded:
        snapshot = tmp_path / "snapshot"
        _installer(snapshot, "SNAPSHOT")
        (home / ".agent-worktrees" / "payload-dir").write_text(
            snapshot.as_posix(), encoding="utf-8"
        )

    proc = _run(tmp_path, _payload(tmp_path / "own"), home)

    assert _selected(proc) == [expected], proc.stderr
    # The stub installer creates no runtime, so the binstub reports that
    # explicitly instead of exec-ing PATH python.
    assert proc.returncode == 1, proc.stderr
    assert "provisioning reported success but no marker-resolved runtime" in proc.stderr
    assert not _fell_through(proc), proc.stdout


def test_snapshot_removed_while_waiting_for_lock_fails_closed(tmp_path: Path) -> None:
    """A snapshot selected before the provision lock must not be replaced by an
    installed-plugin installer when its pointer disappears while waiting."""
    home = _home(tmp_path, installed=True)
    snapshot = tmp_path / "snapshot"
    _installer(snapshot, "SNAPSHOT")
    record = home / ".agent-worktrees" / "payload-dir"
    record.write_text(snapshot.as_posix(), encoding="utf-8")
    # A stub `flock` (first on PATH, so also used where native flock exists)
    # simulates another process removing the pointer during the wait.
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    flock = fake_bin / "flock"
    flock.write_text(f"#!/bin/sh\nrm -f '{record.as_posix()}'\nexit 0\n", encoding="utf-8")
    flock.chmod(flock.stat().st_mode | stat.S_IEXEC)

    proc = _run(tmp_path, _payload(tmp_path / "own"), home)

    assert not record.exists()
    assert proc.returncode == 126, proc.stderr
    assert "selected snapshot changed while waiting; retry." in proc.stderr
    assert _selected(proc) == [], proc.stderr
    assert not _fell_through(proc), proc.stdout


def test_opt_out_still_falls_through_to_path_python(tmp_path: Path) -> None:
    proc = _run(
        tmp_path, _payload(tmp_path / "own"), _home(tmp_path, installed=True), opt_out="1"
    )

    assert proc.returncode == 0, proc.stderr
    assert "PYTHON -m agent_worktrees --version" in proc.stdout
    assert _selected(proc) == [], proc.stderr
