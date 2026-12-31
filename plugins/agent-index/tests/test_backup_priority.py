"""Backup snapshot build/verify run as low-priority background work."""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import TYPE_CHECKING, Any

import pytest

from agent_index.indexing import backup

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path


def _all_wrappers(name: str) -> str | None:
    return f"/usr/bin/{name}"


def _only_nice(name: str) -> str | None:
    return "/usr/bin/nice" if name == "nice" else None


def _no_wrappers(_name: str) -> str | None:
    return None


@pytest.fixture
def posix_wrappers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup, "_POSIX_PRIORITY_WRAPPERS", True)
    monkeypatch.setattr(shutil, "which", _all_wrappers)


@pytest.mark.usefixtures("posix_wrappers")
def test_low_priority_wraps_with_nice_and_idle_ionice() -> None:
    assert backup._low_priority(["tar", "-tf", "x"]) == [
        "nice", "-n", "19", "ionice", "-c", "3", "-t", "tar", "-tf", "x",
    ]


def test_ionice_wrapper_still_runs_command_when_priority_is_denied() -> None:
    ionice = shutil.which("ionice")
    if not backup._POSIX_PRIORITY_WRAPPERS or ionice is None:
        pytest.skip("needs POSIX ionice")
    # Unprivileged callers are denied the realtime IO class, standing in for a
    # container that blocks ``ioprio_set`` for the idle class too.
    probe = subprocess.run([ionice, "-c", "1", "true"], capture_output=True, check=False)
    if probe.returncode == 0:
        pytest.skip("realtime IO class is not denied in this environment")
    wrapped = backup._low_priority(["true"])
    denied = ["1" if arg == "3" else arg for arg in wrapped[wrapped.index("ionice"):]]
    assert subprocess.run(denied, capture_output=True, check=False).returncode == 0


def test_low_priority_skips_missing_wrappers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup, "_POSIX_PRIORITY_WRAPPERS", True)
    monkeypatch.setattr(shutil, "which", _only_nice)
    assert backup._low_priority(["tar", "-tf", "x"]) == ["nice", "-n", "19", "tar", "-tf", "x"]

    monkeypatch.setattr(shutil, "which", _no_wrappers)
    assert backup._low_priority(["tar", "-tf", "x"]) == ["tar", "-tf", "x"]


def test_low_priority_is_direct_without_posix_wrappers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup, "_POSIX_PRIORITY_WRAPPERS", False)
    monkeypatch.setattr(shutil, "which", _all_wrappers)
    assert backup._low_priority(["tar", "-tf", "x"]) == ["tar", "-tf", "x"]


@pytest.mark.usefixtures("posix_wrappers")
def test_backup_build_and_verify_run_at_low_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    (data_dir / "lance" / "chunks.lance").mkdir(parents=True)
    backup_root = tmp_path / "target"
    backup_root.mkdir()
    monkeypatch.setenv("AGENT_INDEX_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AGENT_INDEX_BACKUP_DIR", str(backup_root / "index"))
    monkeypatch.setenv("AGENT_INDEX_BACKUP_MOUNT_ROOT", str(backup_root))
    monkeypatch.setattr(os.path, "ismount", lambda _path: True)
    calls: list[list[str]] = []

    def _fake_run(cmd: Sequence[str], **_kwargs: Any) -> None:
        calls.append(list(cmd))
        if "-cf" in cmd:
            with open(cmd[list(cmd).index("-cf") + 1], "wb") as handle:
                handle.write(b"snapshot")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    assert backup.run_backup() is True
    build, verify = calls
    assert build[:8] == ["nice", "-n", "19", "ionice", "-c", "3", "-t", "tar"]
    assert "-cf" in build
    assert verify[:8] == ["nice", "-n", "19", "ionice", "-c", "3", "-t", "tar"]
    assert "-tf" in verify
