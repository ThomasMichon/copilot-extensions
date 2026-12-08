"""footprint migrate moves durable state between footprints, journaled and reversible."""
from __future__ import annotations

import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_processes as processes


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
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
    def __init__(self, home: Path) -> None:
        self.home = home
        self.calls: list[str] = []
        self.active: dict[str, Any] | None = None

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
        return {}

    def switch(self, context: migration.Context) -> dict[str, Any]:
        self.calls.append("switch")
        return {}

    def resume(self, context: migration.Context) -> dict[str, Any]:
        self.calls.append("resume")
        return {}

    def verify(self, context: migration.Context) -> list[dict[str, Any]]:
        self.calls.append("verify")
        return []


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


def run(action: Callable[..., dict[str, Any]], home: Path, steps: FakeSteps, owner: str = "session-1") -> dict[str, Any]:
    return action(
        home, steps, owner_session=owner, drain_timeout=0, enumerator=nothing_running,
    )


def test_round_trip_keeps_soak_work_and_leaves_completion_notices(home: Path) -> None:
    legacy_profile(home)
    suite = home / ".copilot-extensions"
    legacy = {name: tree(home / name) for name in (".agent-dispatch", ".agent-worktrees", ".demo")}
    steps = FakeSteps(home)

    applied = run(migration.apply, home, steps)

    assert applied["outcome"] == "applied", applied
    assert steps.calls == ["preflight", "stage", "quiesce", "switch", "verify"]
    assert steps.active is not None and steps.active["status"] == "active"
    assert steps.active["ownerSessionId"] == "session-1"
    assert steps.active["startedAt"] == steps.active["enteredAt"] == applied["startedAt"]
    assert steps.active["token"]
    assert_completion_notice(home, applied, "session-1")
    assert (suite / "install-footprint").read_text(encoding="utf-8") == "new\n"
    apps = suite / "apps"
    assert rows(apps / "agent-dispatch" / "tasks.sqlite3") == ["first"]
    assert (apps / "agent-dispatch" / "config.yaml").read_text(encoding="utf-8") == "mode: queue\n"
    assert not (apps / "agent-dispatch" / "versions").exists()
    assert not (apps / "agent-dispatch" / "current-version").exists()
    assert not (apps / "agent-dispatch" / "logs").exists()
    assert (suite / "registry" / "repos.yaml").is_file()
    assert (suite / "registry" / "projects.yaml").is_file()
    assert (suite / "registry" / "config.yaml").is_file()
    assert rows(apps / "agent-worktrees" / "state" / "worktrees-current.sqlite3") == ["wt-1"]
    assert (apps / "agent-worktrees" / "sessions" / "one.json").is_file()
    assert sorted(path.name for path in (apps / "agent-worktrees").iterdir()) == [
        "sessions", "state",
    ]
    assert (suite / "repos" / "demo" / "worktrees" / "abc.json").is_file()
    assert (apps / "worktree-manager" / "toolchain.conf").is_file()
    assert not (apps / "worktree-manager" / "mux-mapping.json").exists()
    assert {name: tree(home / name) for name in legacy} == legacy

    # Soak: work done on the new side must survive the rollback.
    database(apps / "agent-dispatch" / "tasks.sqlite3", "soak")
    write(suite / "repos" / "demo" / "config.yaml", "project: demo\nsoak: true\n")
    write(suite / "repos" / "demo" / "worktrees" / "new.json", '{"id": "new"}\n')
    rolled = run(migration.rollback, home, steps, owner="session-2")

    assert rolled["outcome"] == "rolled-back", rolled
    assert_completion_notice(home, rolled, "session-2")
    assert (suite / "install-footprint").read_text(encoding="utf-8") == "legacy\n"
    assert rows(home / ".agent-dispatch" / "tasks.sqlite3") == ["first", "soak"]
    assert (home / ".demo" / "config.yaml").read_text(encoding="utf-8").endswith("soak: true\n")
    assert (home / ".demo" / "worktrees" / "new.json").is_file()
    assert (home / ".agent-worktrees" / "repos.yaml").read_text(encoding="utf-8").startswith(
        "repos:"
    )

    # The rolled-back profile migrates again; earlier journals account for the new side.
    again = run(migration.apply, home, FakeSteps(home), owner="session-3")
    assert again["outcome"] == "applied", again
    assert rows(apps / "agent-dispatch" / "tasks.sqlite3") == ["first", "soak"]


def test_ssh_carriers_are_never_copied_or_switched(home: Path) -> None:
    legacy_profile(home)
    carriers = {name: tree(home / name) for name in (".agent-ssh", ".agent-ssh-service")}

    plan = migration.plan(home, FakeSteps(home), enumerator=nothing_running)
    applied = run(migration.apply, home, FakeSteps(home))
    rolled = run(migration.rollback, home, FakeSteps(home))

    assert [entry["app"] for entry in plan["stateMap"]["protected"]] == [
        "agent-ssh", "agent-ssh-service",
    ]
    assert applied["outcome"] == "applied" and rolled["outcome"] == "rolled-back"
    assert {name: tree(home / name) for name in carriers} == carriers
    apps = home / ".copilot-extensions" / "apps"
    assert not (apps / "agent-ssh").exists() and not (apps / "agent-ssh-service").exists()


def start_detached_holder(path: Path) -> int:
    """A process outside this test's process tree whose command line names ``path``."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
    launcher = (
        "import subprocess, sys\n"
        "flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)\n"
        "python = getattr(sys, '_base_executable', sys.executable)\n"
        "child = subprocess.Popen([python, '-c', 'import time; time.sleep(120)',"
        " sys.argv[1]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,"
        " stderr=subprocess.DEVNULL, creationflags=flags, start_new_session=True)\n"
        "print(child.pid)\n"
    )
    if os.name != "nt":
        launcher = launcher.replace(", creationflags=flags", "")
    completed = subprocess.run(
        [sys.executable, "-c", launcher, str(path)], capture_output=True, text=True,
        check=True, timeout=60, creationflags=flags,
    )
    pid = int(completed.stdout.strip())
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        found = {process.pid: process for process in processes.enumerate_processes()}
        if pid in found and str(path.name) in (found[pid].cmdline or ""):
            return pid
        time.sleep(0.1)
    raise AssertionError(f"holder {pid} never appeared")


def test_held_writer_stops_apply_before_copy_with_nothing_changed(home: Path) -> None:
    legacy_profile(home)
    suite = home / ".copilot-extensions"
    before = tree(home)
    steps = FakeSteps(home)
    pid = start_detached_holder(home / ".agent-dispatch" / "tasks.sqlite3")
    result: dict[str, Any] = {}
    try:
        result = migration.apply(
            home, steps, owner_session="session-1", drain_timeout=1.0, drain_interval=0.1,
        )
    finally:
        for holder in {pid, *(found["pid"] for found in result.get("holders", []))}:
            try:
                os.kill(holder, signal.SIGTERM)
            except OSError:
                pass

    assert result["outcome"] == "stopped-before-copy", result
    assert pid in [holder["pid"] for holder in result["holders"]]
    assert steps.calls == ["preflight", "stage", "quiesce", "resume"]
    assert_completion_notice(home, result, "session-1")
    assert tree(home, skip=(".copilot-extensions/maintenance.json",)) == before
    assert not (suite / "apps").exists() and not (suite / "footprint-migration").exists()
    assert not (suite / "install-footprint").exists()


def test_held_writer_stops_rollback_before_copy_back(home: Path) -> None:
    legacy_profile(home)
    suite = home / ".copilot-extensions"
    assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"
    database(suite / "apps" / "agent-dispatch" / "tasks.sqlite3", "soak")
    before = tree(home, skip=(".copilot-extensions/maintenance.json",))
    steps = FakeSteps(home)
    pid = start_detached_holder(suite / "apps" / "agent-dispatch" / "tasks.sqlite3")
    result: dict[str, Any] = {}
    try:
        result = migration.rollback(
            home, steps, owner_session="session-2", drain_timeout=1.0, drain_interval=0.1,
        )
    finally:
        for holder in {pid, *(found["pid"] for found in result.get("holders", []))}:
            try:
                os.kill(holder, signal.SIGTERM)
            except OSError:
                pass

    assert result["outcome"] == "stopped-before-copy", result
    assert pid in [holder["pid"] for holder in result["holders"]]
    assert steps.calls == ["preflight", "quiesce", "resume"]
    assert_completion_notice(home, result, "session-2")
    assert tree(home, skip=(".copilot-extensions/maintenance.json",)) == before
    assert rows(home / ".agent-dispatch" / "tasks.sqlite3") == ["first"]
    assert (suite / "install-footprint").read_text(encoding="utf-8") == "new\n"


def test_apply_refuses_when_target_root_holds_foreign_state(home: Path) -> None:
    legacy_profile(home)
    apps = home / ".copilot-extensions" / "apps"
    write(apps / "agent-dispatch" / "versions" / "0.2.0" / "app.py", "staged\n")
    write(apps / "agent-dispatch" / "current-version", "0.2.0\n")
    write(apps / "agent-dispatch" / "stray.json", "{}\n")
    before = tree(home)
    steps = FakeSteps(home)

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "refused"
    foreign = [r for r in result["refusals"] if r["reason"] == "target-has-foreign-state"]
    assert len(foreign) == 1 and foreign[0]["count"] == 1
    assert foreign[0]["paths"] == [str(apps / "agent-dispatch" / "stray.json")]
    assert steps.calls == ["preflight"]
    assert tree(home) == before


def test_plan_is_read_only_and_real_apply_refuses_unwired_steps(
    home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    legacy_profile(home)
    before = tree(home)
    entries_before = sorted(path.as_posix() for path in home.rglob("*"))

    assert migration.main(["migrate", "--plan"]) == 0
    plan = json.loads(capsys.readouterr().out)

    assert sorted(path.as_posix() for path in home.rglob("*")) == entries_before
    assert tree(home) == before
    assert plan["direction"] == "legacy-to-new" and plan["selector"] == "legacy"
    kinds = {(root["app"], root["kind"]) for root in plan["stateMap"]["roots"]}
    assert {("agent-worktrees", "registry"), ("agent-worktrees", "state"),
            ("demo", "project"), ("agent-dispatch", "app")} <= kinds
    assert not plan["ready"]
    reasons = {refusal["reason"] for refusal in plan["refusals"]}
    assert {"source-tree-required", "setup-unwired"} <= reasons

    assert migration.main(["migrate", "--apply", "--owner-session", "session-1"]) == 2
    refused = json.loads(capsys.readouterr().out)
    assert refused["outcome"] == "refused"
    assert tree(home) == before
    assert not (home / ".copilot-extensions" / "maintenance.json").exists()
