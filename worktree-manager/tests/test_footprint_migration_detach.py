"""The detached footprint migrate runner, its receipt and the ``--status`` reader.

The runner is never really spawned: launch takes an injected spawner and a fake
process table, so no process outlives a test and the real profile is untouched.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from _footprint_migration_fixtures import FakeSteps, isolate_home, legacy_profile

from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_detach as detaching
from worktree_manager import runtime_identity
from worktree_manager.footprint_migration_processes import ProcessInfo


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(runtime_identity, "running_slot", lambda: None)
    return isolate_home(tmp_path, monkeypatch)


class Table:
    """A process table the fake spawner adds the runner to."""

    def __init__(self) -> None:
        self.processes = [ProcessInfo(os.getpid(), None, sys.executable, "python", started=10)]
        self.spawned: list[tuple[list[str], dict[str, str], Path, Path]] = []
        self.next = 5000

    def enumerate(self) -> list[ProcessInfo]:
        return list(self.processes)

    def spawner(self, command: list[str], env: dict[str, str], cwd: Path, log: Path) -> int:
        self.spawned.append((command, env, cwd, log))
        self.next += 1
        self.processes.append(ProcessInfo(self.next, None, command[0], " ".join(command),
                                          started=20 + self.next))
        return self.next

    def exit(self, pid: int) -> None:
        self.processes = [process for process in self.processes if process.pid != pid]


def launch(home: Path, table: Table, refusals: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return detaching.launch(
        home, mode="apply", arguments=["--apply", "--owner-session", "session-1"],
        refusals=refusals or [], report={"direction": migration.FORWARD},
        spawner=table.spawner, enumerator=table.enumerate,
    )


APPLIED = {
    "action": "footprint-migrate", "mode": "apply", "outcome": "applied",
    "migrationId": "20260101T000000Z-abcd", "journal": "journal.json",
    "steps": [
        {"step": "quiesce", "result": {
            "stopped": ["agent-dispatch"], "notes": [],
            "waitingFor": [{"pid": 7, "class": "picker", "advice": "close the Picker window"}],
        }},
        {"step": "switch", "result": {
            "started": ["agent-vault", "agent-dispatch"],
            "notes": ["the vault service restarts locked"],
        }},
    ],
}


def test_launch_run_and_status_report_the_whole_detached_migration(home: Path) -> None:
    table = Table()

    launched = launch(home, table)

    assert launched["outcome"] == "detached", launched
    command, env, cwd, log = table.spawned[0]
    assert command[command.index("-m"):] == [
        "-m", "worktree_manager", "footprint", "migrate",
        "--apply", "--owner-session", "session-1", "--runner-of", str(os.getpid()),
    ]
    assert cwd == detaching.runner_dir(home) and log == cwd / "runner.log"
    state = detaching.read_state(home)
    assert state is not None
    assert (state["status"], state["pid"], state["invokerPid"], state["invokerStarted"]) == (
        "starting", launched["pid"], os.getpid(), 10,
    )
    assert detaching.status(home, table.enumerate)["running"] is True

    refused = launch(home, table)
    assert refused["outcome"] == "refused"
    assert refused["refusals"] == [
        {"step": "detach", "reason": "runner-active", "pid": launched["pid"]},
    ]
    assert len(table.spawned) == 1

    def migrate(progress: detaching.Progress) -> dict[str, Any]:
        progress("stage: done")
        return APPLIED

    table.exit(os.getpid())
    result = detaching.run(home, os.getpid(), migrate, enumerator=table.enumerate)

    assert result is APPLIED
    report = detaching.status(home, table.enumerate)
    assert report["outcome"] == "applied" and "running" not in report
    summary = report["receipt"]["summary"]
    assert summary["stopped"] == ["agent-dispatch"]
    assert summary["started"] == ["agent-vault", "agent-dispatch"]
    assert [step["class"] for step in summary["operatorSteps"]] == ["picker"]
    assert summary["notes"] == ["the vault service restarts locked"]
    assert summary["advice"] == [
        "to return to the legacy footprint: worktree-manager footprint migrate --rollback --detach",
    ]
    assert report["receipt"]["migrationId"] == APPLIED["migrationId"]
    messages = [line.split(" ", 1)[1] for line in report["progress"]]
    assert messages == [f"runner {os.getpid()} started", "stage: done", "finished: applied"]

    relaunched = launch(home, table)

    assert relaunched["outcome"] == "detached", relaunched
    history = list((detaching.runner_dir(home) / "history").iterdir())
    assert len(history) == 1
    assert sorted(path.name for path in history[0].iterdir()) == [
        "progress.log", "receipt.json", "state.json",
    ]
    report = detaching.status(home, table.enumerate)
    assert (report["outcome"], "receipt" in report) == ("starting", False)


def test_launch_refusals_and_spawn_failures_leave_no_live_runner(home: Path) -> None:
    table = Table()

    refused = launch(home, table, [{"step": "stage", "reason": "stage-footprint-missing"}])

    assert refused["outcome"] == "refused"
    assert detaching.read_state(home) is None
    assert detaching.status(home, table.enumerate)["outcome"] == "no-runner"

    def broken(command: list[str], env: dict[str, str], cwd: Path, log: Path) -> int:
        raise OSError("launch blocked by policy")

    failed = detaching.launch(
        home, mode="apply", arguments=["--apply"], refusals=[], report={},
        spawner=broken, enumerator=table.enumerate,
    )

    assert failed["outcome"] == "refused"
    assert failed["refusals"][0]["reason"] == "detach-refused"
    assert "launch blocked by policy" in failed["refusals"][0]["detail"]
    state = detaching.read_state(home)
    assert state is not None and (state["status"], state["outcome"]) == ("finished", "refused")
    assert launch(home, table)["outcome"] == "detached"


def test_runner_waits_for_its_invoker_and_records_a_crashed_migration(home: Path) -> None:
    invoker = ProcessInfo(4242, None, "python.exe", "python", started=5)
    clock = iter(range(0, 1000, 10))
    slept: list[float] = []

    def migrate(progress: detaching.Progress) -> dict[str, Any]:
        raise RuntimeError("journal disk full")

    result = detaching.run(
        home, 4242, migrate, enumerator=lambda: [invoker], wait=30, sleep=slept.append,
        monotonic=lambda: float(next(clock)),
    )

    assert result["outcome"] == "failed" and "journal disk full" in result["error"]
    assert slept
    receipt = json.loads((detaching.runner_dir(home) / "receipt.json").read_text(encoding="utf-8"))
    assert receipt["result"]["outcome"] == "failed"
    assert receipt["summary"]["advice"] == [
        "the outgoing footprint stays selected and its services were restarted",
    ]
    report = detaching.status(home, lambda: [invoker])
    assert report["outcome"] == "failed"
    assert any("invoker 4242 still running after 30s" in line for line in report["progress"])


@pytest.mark.parametrize(("result", "advice"), [
    ({"outcome": "rolled-back"}, "to migrate again"),
    ({"outcome": "stopped-before-copy"}, "nothing was copied or switched"),
    ({"outcome": "refused"}, "nothing changed"),
    ({"outcome": "failed", "resumeSkipped": "switch-committed"}, "incoming footprint stays"),
    ({"outcome": "failed", "steps": [{"step": "keep", "result": {"started": ["agent-dispatch"]}}]},
     "incoming footprint stays"),
])
def test_receipt_advice_names_the_way_back(result: dict[str, Any], advice: str) -> None:
    summary = detaching.summarize(result)

    assert advice in summary["advice"][0]
    if result.get("steps"):
        assert summary["started"] == ["agent-dispatch"]


def test_runner_command_runs_the_same_manager_without_pinned_roots(
    home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(home / ".worktree-manager"))
    monkeypatch.setenv("PYTHONPATH", "source-tree")

    command, env = detaching.runner_command(["--apply"])

    assert command[-5:] == ["-m", "worktree_manager", "footprint", "migrate", "--apply"]
    assert env["PYTHONPATH"] == "source-tree"
    assert "WORKTREE_MANAGER_ROOT" not in env

    slot = tmp_path / "manager" / "versions" / "2.0"
    monkeypatch.setattr(runtime_identity, "running_slot", lambda: slot)
    with pytest.raises(RuntimeError, match="constructed Manager runtime"):
        detaching.runner_command(["--apply"])

    bootstrap = slot / ".runtime-bootstrap" / "runtime_launcher.py"
    bootstrap.parent.mkdir(parents=True)
    bootstrap.write_text("", encoding="utf-8")
    (slot / ".install-complete.json").write_text("{}", encoding="utf-8")

    command, env = detaching.runner_command(["--apply"])

    assert command[1:7] == ["-I", "-S", "-B", "-X", "utf8", str(bootstrap)]
    assert env["WORKTREE_MANAGER_ROOT"] == str(tmp_path / "manager")
    assert "PYTHONPATH" not in env


def test_detach_assesses_here_but_lets_the_runner_leave_this_session(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)
    host = home / ".agent-worktrees" / "bin" / "agent-worktrees.exe"
    table = [
        ProcessInfo(4242, None, str(host), f'"{host}" run -- copilot', started=1),
        ProcessInfo(os.getpid(), 4242, sys.executable, "python -m pytest", started=2),
    ]
    launched: list[dict[str, Any]] = []

    def launch(home: Path, **kwargs: Any) -> dict[str, Any]:
        launched.append(kwargs)
        return {"outcome": "detached"}

    monkeypatch.setattr(detaching, "launch", launch)
    args = migration._parser().parse_args(
        ["migrate", "--apply", "--detach", "--footprint", "prepared", "--drain-timeout", "5"],
    )
    options = {"owner_session": "session-1", "drain_timeout": 5.0, "enumerator": lambda: table}

    assert migration.plan(home, FakeSteps(home), enumerator=lambda: table)["refusals"][0][
        "reason"
    ] == "hosted-by-state-writer"
    migration._detach(home, args, FakeSteps(home), options)

    assert launched[0]["refusals"] == []
    assert launched[0]["arguments"] == [
        "--apply", "--owner-session", "session-1", "--drain-timeout", "5.0",
        "--footprint", str(Path("prepared").absolute()),
    ]

    migration._detach(home, args, FakeSteps(home), {**options, "owner_session": None})

    assert [refusal["reason"] for refusal in launched[1]["refusals"]] == [
        "owner-session-required",
    ]


def test_status_without_a_runner_is_a_successful_read(
    home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert migration.main(["migrate", "--status"]) == 0

    assert json.loads(capsys.readouterr().out)["outcome"] == "no-runner"
    assert not (home / ".copilot-extensions").exists()


@pytest.mark.parametrize("argv", [
    ["migrate", "--plan", "--detach"],
    ["migrate", "--status", "--detach"],
    ["migrate", "--apply", "--detach", "--runner-of", "5"],
    ["migrate", "--apply", "--footprint", "prepared", "--source", "repo"],
    ["migrate", "--apply", "--drain-timeout", "4000"],
])
def test_invalid_combinations_are_usage_errors(home: Path, argv: list[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        migration.main(argv)

    assert raised.value.code == 2
    assert not (home / ".copilot-extensions").exists()
