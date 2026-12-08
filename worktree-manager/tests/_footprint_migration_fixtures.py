"""Shared isolated-profile builders for the footprint migrate tests."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_processes as processes

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "home"
    root.mkdir()
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("USERPROFILE", str(root))
    monkeypatch.delenv("COPILOT_EXTENSIONS_DURABLE_HOME", raising=False)
    monkeypatch.delenv("COPILOT_AGENT_SESSION_ID", raising=False)
    return root


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def database(path: Path, *rows: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute("create table if not exists items (name text)")
        connection.executemany("insert into items values (?)", [(row,) for row in rows])
        connection.commit()
    finally:
        connection.close()
    return path


def rows(path: Path) -> list[str]:
    connection = sqlite3.connect(path)
    try:
        return [row[0] for row in connection.execute("select name from items order by rowid")]
    finally:
        connection.close()


def crash_leave_wal(path: Path, row: str) -> None:
    """Commit ``row`` into ``path``'s write-ahead log and exit without a checkpoint."""
    script = (
        "import os, sqlite3, sys\n"
        "connection = sqlite3.connect(sys.argv[1])\n"
        "connection.execute('pragma journal_mode=wal')\n"
        "connection.execute('pragma wal_autocheckpoint=0')\n"
        "connection.execute('insert into items values (?)', (sys.argv[2],))\n"
        "connection.commit()\n"
        "os._exit(0)\n"
    )
    subprocess.run(
        [sys.executable, "-c", script, str(path), row], check=True, timeout=60,
        creationflags=_NO_WINDOW,
    )
    assert Path(f"{path}-wal").stat().st_size > 0


def link_directory(link: Path, target: Path) -> None:
    """A junction on Windows, a directory symlink elsewhere."""
    target.mkdir(parents=True, exist_ok=True)
    link.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def tree(root: Path, *, skip: tuple[str, ...] = ()) -> dict[str, str]:
    result = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_file() and rel not in skip:
            result[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def legacy_profile(home: Path) -> None:
    dispatch = home / ".agent-dispatch"
    database(dispatch / "tasks.sqlite3", "first")
    write(dispatch / "config.yaml", "mode: queue\n")
    write(dispatch / "versions" / "0.1.0" / "app.py", "slot\n")
    write(dispatch / "current-version", "0.1.0\n")
    write(dispatch / "logs" / "dispatch.log", "noise\n")
    worktrees = home / ".agent-worktrees"
    write(worktrees / "repos.yaml", "repos:\n  demo:\n    class: worktree\n")
    write(worktrees / "projects.yaml", "projects:\n  demo:\n    config_dir: ~/.demo\n")
    write(worktrees / "config.yaml", "default: demo\n")
    write(worktrees / "accounts.yaml", "accounts: {}\n")
    write(worktrees / "sessions" / "one.json", "{}\n")
    write(worktrees / "psmux" / "psmux.exe", "host\n")
    database(worktrees / "worktrees-current.sqlite3", "wt-1")
    write(home / ".demo" / "config.yaml", "project: demo\n")
    write(home / ".demo" / "worktrees" / "abc.json", '{"id": "abc"}\n')
    write(home / ".worktree-manager" / "toolchain.conf", "python=3.11\n")
    write(home / ".worktree-manager" / "mux-mapping.json", "{}\n")
    write(home / ".agent-ssh" / "config.json", '{"relay": true}\n')
    database(home / ".agent-ssh-service" / "state.sqlite3", "carrier")


class FakeSteps:
    """Records every step; optional hooks act like services during the switch."""

    def __init__(
        self, home: Path, *, on_switch: Callable[[], object] | None = None,
        problems: tuple[dict[str, Any], ...] = (), unswitch_error: Exception | None = None,
        restored_error: Exception | None = None,
        keep_error: Exception | None = None, relaunch_error: Exception | None = None,
    ) -> None:
        self.home = home
        self.calls: list[str] = []
        self.active: dict[str, Any] | None = None
        self.active_mode: int | None = None
        self.on_switch = on_switch
        self.problems = problems
        self.unswitch_error = unswitch_error
        self.restored_error = restored_error
        self.keep_error = keep_error
        self.relaunch_error = relaunch_error
        # (outcome, whether the maintenance record was still held) per relaunch.
        self.relaunches: list[tuple[str, bool]] = []

    def preflight(self, context: migration.Context) -> list[dict[str, Any]]:
        self.calls.append("preflight")
        return []

    def stage(self, context: migration.Context) -> dict[str, Any]:
        self.calls.append("stage")
        return {}

    def quiesce(self, context: migration.Context) -> dict[str, Any]:
        self.calls.append("quiesce")
        suite = self.home / ".copilot-extensions"
        assert (suite / "maintenance").exists()
        self.active = json.loads((suite / "maintenance.json").read_text(encoding="utf-8"))
        self.active_mode = mode(suite / "maintenance.json")
        return {}

    def switch(self, context: migration.Context) -> dict[str, Any]:
        self.calls.append("switch")
        if self.on_switch is not None:
            self.on_switch()
        return {}

    def unswitch(self, context: migration.Context) -> dict[str, Any]:
        self.calls.append("unswitch")
        if self.unswitch_error is not None:
            raise self.unswitch_error
        return {}

    def restored(self, context: migration.Context) -> dict[str, Any]:
        self.calls.append("restored")
        if self.restored_error is not None:
            raise self.restored_error
        return {}

    def keep(self, context: migration.Context) -> dict[str, Any]:
        self.calls.append("keep")
        if self.keep_error is not None:
            raise self.keep_error
        return {}

    def resume(self, context: migration.Context) -> dict[str, Any]:
        self.calls.append("resume")
        return {}

    def relaunch(self, context: migration.Context, outcome: str) -> dict[str, Any]:
        held = (self.home / ".copilot-extensions" / "maintenance").exists()
        self.relaunches.append((outcome, held))
        if self.relaunch_error is not None:
            raise self.relaunch_error
        return {"relaunched": [], "failed": []}

    def verify(self, context: migration.Context) -> list[dict[str, Any]]:
        self.calls.append("verify")
        return list(self.problems)


def nothing_running() -> list[processes.ProcessInfo]:
    return []


def assert_completion_notice(home: Path, result: dict[str, Any], owner: str) -> None:
    suite = home / ".copilot-extensions"
    assert not (suite / "maintenance").exists()
    notice = json.loads((suite / "maintenance.json").read_text(encoding="utf-8"))
    assert notice == {
        "version": 1, "status": "complete", "ownerSessionId": owner,
        "startedAt": result["startedAt"], "summary": notice["summary"],
    }
    assert result["migrationId"] in notice["summary"]


def run(
    action: Callable[..., dict[str, Any]], home: Path, steps: migration.Steps,
    owner: str = "session-1",
    enumerator: processes.Enumerator = nothing_running,
) -> dict[str, Any]:
    return action(home, steps, owner_session=owner, drain_timeout=0, enumerator=enumerator)


def selector(home: Path) -> str:
    return (home / ".copilot-extensions" / "install-footprint").read_text(encoding="utf-8")


def journal(result: dict[str, Any]) -> dict[str, Any]:
    home = Path(result["home"])
    path = home / ".copilot-extensions" / "footprint-migration" / result["migrationId"]
    value: dict[str, Any] = json.loads((path / "journal.json").read_text(encoding="utf-8"))
    return value


def start_holder(path: Path) -> subprocess.Popen[bytes]:
    """A sleeping child process whose command line names ``path``.

    The base interpreter avoids a venv redirector, so the handle is the process
    that names ``path``; callers terminate only this handle.
    """
    python = getattr(sys, "_base_executable", None) or sys.executable
    holder = subprocess.Popen(
        [python, "-c", "import time; time.sleep(120)", str(path)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=_NO_WINDOW,
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        found = {process.pid: process for process in processes.enumerate_processes()}
        if holder.pid in found and path.name in (found[holder.pid].cmdline or ""):
            return holder
        time.sleep(0.1)
    stop_holder(holder)
    raise AssertionError(f"holder {holder.pid} never appeared")


def stop_holder(holder: subprocess.Popen[bytes]) -> None:
    holder.terminate()
    holder.wait(timeout=30)


def detached_from_test(holder: subprocess.Popen[bytes]) -> processes.Enumerator:
    """The real census, with the holder reported as unrelated to this test process."""

    def enumerate_processes() -> list[processes.ProcessInfo]:
        return [
            dataclasses.replace(process, parent=None) if process.pid == holder.pid else process
            for process in processes.enumerate_processes()
        ]

    return enumerate_processes
