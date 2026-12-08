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
from worktree_manager import footprint_migration_processes as process_census
from worktree_manager import runtime_identity
from worktree_manager.footprint_migration_processes import ProcessInfo
from worktree_manager.mux_file_lock import _try_lock_file_once, _unlock_file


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

    def spawner(
        self, command: list[str], env: dict[str, str], cwd: Path, log: Path,
    ) -> tuple[int, int | None]:
        self.spawned.append((command, env, cwd, log))
        self.next += 1
        self.processes.append(ProcessInfo(self.next, None, command[0], " ".join(command),
                                          started=20 + self.next))
        return self.next, 20 + self.next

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
        "--run-id", launched["runId"],
    ]
    assert cwd == detaching.runner_dir(home) and log == cwd / "runner.log"
    state = detaching.read_state(home)
    assert state is not None
    assert (state["status"], state["pid"], state["invokerPid"], state["invokerStarted"]) == (
        "starting", launched["pid"], os.getpid(), 10,
    )
    assert state["runId"] == launched["runId"]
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
    result = detaching.run(home, os.getpid(), migrate, run_id=launched["runId"],
                           enumerator=table.enumerate)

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

    def broken(
        command: list[str], env: dict[str, str], cwd: Path, log: Path,
    ) -> tuple[int, int | None]:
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


def test_a_runner_that_dies_starting_never_lends_its_pid_to_a_later_process(home: Path) -> None:
    table = Table()
    launched = launch(home, table)
    state = detaching.read_state(home)
    assert state is not None and state["pidStarted"] == 20 + launched["pid"]

    # The runner dies before recording itself, and an unrelated process reuses its PID.
    table.exit(launched["pid"])
    table.processes.append(
        ProcessInfo(launched["pid"], None, "notepad.exe", "notepad", started=99999),
    )

    assert detaching.status(home, table.enumerate)["running"] is False
    assert launch(home, table)["outcome"] == "detached"


def uncertain_spawner(
    table: Table, *, cleanup_confirmed: bool = False, survives: bool = True,
    identified: bool = True,
) -> detaching.Spawner:
    import agent_procutil

    def spawn(
        command: list[str], env: dict[str, str], cwd: Path, log: Path,
    ) -> tuple[int, int | None]:
        if survives:
            table.processes.append(ProcessInfo(6001, None, command[0], " ".join(command),
                                               started=61))
        raise agent_procutil.DaemonSpawnError(
            "daemon instance commit failed", cleanup_confirmed=cleanup_confirmed,
            process_created=True if identified else None,
            process_identity=(6001, "windows:1") if identified else None,
        )

    return spawn


def test_a_spawn_whose_child_may_survive_keeps_the_launch_reserved(home: Path) -> None:
    table = Table()

    result = detaching.launch(
        home, mode="apply", arguments=["--apply"], refusals=[], report={},
        spawner=uncertain_spawner(table), enumerator=table.enumerate,
    )

    assert result["outcome"] == "launch-uncertain", result
    assert result["pid"] == 6001 and "daemon instance commit failed" in result["error"]
    assert "--status" in " ".join(result["advice"])
    assert migration._exit_code(result) != 0
    state = detaching.read_state(home)
    assert state is not None
    assert (state["status"], state["pid"], state["pidStarted"]) == ("launch-uncertain", 6001, 61)
    # The child may still start: its run stays the recorded one, so it may migrate.
    assert detaching._owns(home, result["runId"])
    assert detaching.status(home, table.enumerate)["running"] is True
    assert launch(home, table)["refusals"] == [
        {"step": "detach", "reason": "runner-active", "pid": 6001},
    ]

    table.exit(6001)

    assert launch(home, table)["outcome"] == "detached"


@pytest.mark.parametrize(("cleanup_confirmed", "survives"), [(True, True), (False, False)])
def test_a_spawn_failure_whose_child_is_gone_is_a_plain_refusal(
    home: Path, cleanup_confirmed: bool, survives: bool,
) -> None:
    table = Table()

    result = detaching.launch(
        home, mode="apply", arguments=["--apply"], refusals=[], report={},
        spawner=uncertain_spawner(table, cleanup_confirmed=cleanup_confirmed, survives=survives),
        enumerator=table.enumerate,
    )

    assert result["outcome"] == "refused", result
    assert result["refusals"][0]["reason"] == "detach-refused"
    state = detaching.read_state(home)
    assert state is not None and (state["status"], state["outcome"]) == ("finished", "refused")


def uncertain_without_a_pid(home: Path, table: Table) -> dict[str, Any]:
    result = detaching.launch(
        home, mode="apply", arguments=["--apply"], refusals=[], report={},
        spawner=uncertain_spawner(table, survives=False, identified=False),
        enumerator=table.enumerate,
    )
    assert result["outcome"] == "launch-uncertain", result
    assert result["pid"] is None
    return result


def test_an_unidentified_uncertain_launch_stays_reserved_after_its_invoker_exits(
    home: Path,
) -> None:
    table = Table()
    result = uncertain_without_a_pid(home, table)
    assert "--settle-launch" in " ".join(result["advice"])

    # The invoker's normal exit is no evidence the unidentified child is gone.
    table.exit(os.getpid())

    report = detaching.status(home, table.enumerate)
    assert report["running"] is True and "--settle-launch" in report["settle"]
    refused = launch(home, table)
    assert refused["outcome"] == "refused"
    [refusal] = refused["refusals"]
    assert (refusal["reason"], refusal["pid"]) == ("runner-active", None)
    assert "--settle-launch" in refusal["advice"]
    assert detaching._owns(home, result["runId"])


def test_binding_the_child_settles_an_unidentified_uncertain_launch(home: Path) -> None:
    table = Table()
    result = uncertain_without_a_pid(home, table)
    table.exit(os.getpid())

    def migrate(progress: detaching.Progress) -> dict[str, Any]:
        state = detaching.read_state(home)
        assert state is not None and state["pid"] == os.getpid()
        return APPLIED

    # The child binds its own identity, then runs: its liveness is tracked from then on.
    assert detaching.run(home, os.getpid(), migrate, run_id=result["runId"],
                         enumerator=table.enumerate, wait=0) is APPLIED
    assert launch(home, table)["outcome"] == "detached"


def test_settling_an_uncertain_launch_needs_evidence_its_runner_is_not_running(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = Table()
    monkeypatch.setattr(process_census, "enumerate_processes", table.enumerate)
    assert detaching.settle(home, table.enumerate)["refusals"] == [
        {"step": "detach", "reason": "nothing-to-settle", "status": None},
    ]
    result = uncertain_without_a_pid(home, table)
    table.exit(os.getpid())
    late = ProcessInfo(7001, None, "python.exe", f"python -m worktree_manager footprint migrate "
                       f"--apply --run-id {result['runId']}", started=71)
    table.processes.append(late)

    refused = detaching.settle(home, table.enumerate)

    assert refused["outcome"] == "refused"
    assert refused["refusals"] == [
        {"step": "detach", "reason": "runner-may-be-running", "pids": [7001]},
    ]
    assert detaching._owns(home, result["runId"])

    table.exit(7001)
    assert migration.main(["migrate", "--settle-launch"]) == 0
    settled = json.loads(capsys.readouterr().out)
    assert settled["outcome"] == "launch-settled" and settled["runId"] == result["runId"]
    state = detaching.read_state(home)
    assert state is not None and (state["status"], state["outcome"]) == (
        "finished", "launch-settled",
    )
    # A child that starts only now is superseded: it migrates and records nothing.
    migrated: list[str] = []

    def migrate(progress: detaching.Progress) -> dict[str, Any]:
        migrated.append("ran")
        return APPLIED

    late_run = detaching.run(home, os.getpid(), migrate, run_id=result["runId"],
                             enumerator=table.enumerate, wait=0)
    assert late_run["refusals"][0]["reason"] == "runner-superseded" and migrated == []

    launched = launch(home, table)
    assert launched["outcome"] == "detached"
    assert detaching.settle(home, table.enumerate)["refusals"] == [
        {"step": "detach", "reason": "nothing-to-settle", "status": "starting"},
    ]


def test_settling_refuses_while_an_identified_uncertain_runner_lives(home: Path) -> None:
    table = Table()
    detaching.launch(
        home, mode="apply", arguments=["--apply"], refusals=[], report={},
        spawner=uncertain_spawner(table), enumerator=table.enumerate,
    )

    assert detaching.settle(home, table.enumerate)["refusals"] == [
        {"step": "detach", "reason": "runner-may-be-running", "pids": [6001]},
    ]


def test_a_child_that_cannot_bind_under_the_launch_lock_migrates_nothing(home: Path) -> None:
    table = Table()
    result = uncertain_without_a_pid(home, table)
    before = detaching.read_state(home)
    folder = detaching.runner_dir(home)
    migrated: list[str] = []

    def migrate(progress: detaching.Progress) -> dict[str, Any]:
        migrated.append("ran")
        return APPLIED

    with (folder / "launch.lock").open("a+b") as held:
        assert _try_lock_file_once(held)
        try:
            refused = detaching.run(
                home, os.getpid(), migrate, run_id=result["runId"],
                enumerator=table.enumerate, wait=0, bind_wait=0,
            )
        finally:
            _unlock_file(held)

    assert refused["refusals"] == [
        {"step": "detach", "reason": "runner-unbound", "runId": result["runId"]},
    ]
    assert migrated == [] and detaching.read_state(home) == before


def test_a_launch_in_progress_refuses_a_concurrent_one_without_spawning(home: Path) -> None:
    table = Table()
    folder = detaching.runner_dir(home)
    folder.mkdir(parents=True, exist_ok=True)

    with (folder / "launch.lock").open("a+b") as held:
        assert _try_lock_file_once(held)
        try:
            refused = launch(home, table)
        finally:
            _unlock_file(held)

    assert refused["outcome"] == "refused"
    assert refused["refusals"] == [{"step": "detach", "reason": "runner-launching"}]
    assert table.spawned == [] and detaching.read_state(home) is None
    assert launch(home, table)["outcome"] == "detached"


def test_a_superseded_runner_migrates_and_writes_nothing(home: Path) -> None:
    table = Table()
    first = launch(home, table)
    table.exit(first["pid"])
    table.exit(os.getpid())
    second = launch(home, table)
    assert second["outcome"] == "detached" and second["runId"] != first["runId"]
    before = detaching.read_state(home)
    migrated: list[str] = []

    def migrate(progress: detaching.Progress) -> dict[str, Any]:
        migrated.append("ran")
        return APPLIED

    result = detaching.run(home, os.getpid(), migrate, run_id=first["runId"],
                           enumerator=table.enumerate, wait=0)

    assert result["refusals"] == [
        {"step": "detach", "reason": "runner-superseded", "runId": first["runId"]},
    ]
    assert migrated == [] and detaching.read_state(home) == before
    assert not (detaching.runner_dir(home) / "receipt.json").exists()

    def superseding(progress: detaching.Progress) -> dict[str, Any]:
        detaching._update(home, runId="another-run")
        return APPLIED

    assert detaching.run(home, os.getpid(), superseding, run_id=second["runId"],
                         enumerator=table.enumerate, wait=0) is APPLIED
    assert not (detaching.runner_dir(home) / "receipt.json").exists()
    after = detaching.read_state(home)
    assert after is not None and after["status"] == "running"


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
    assert receipt["selector"] == "legacy"
    assert receipt["summary"]["advice"] == [
        "the migration failed; the 'legacy' footprint is selected: inspect the progress log "
        "and journal",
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


RESUMED = {"step": "resume", "result": {"started": ["agent-dispatch"]}}


@pytest.mark.parametrize(("result", "selector", "present", "absent"), [
    # A release failure after a completed apply: the new footprint is selected and live.
    ({"outcome": "failed", "mode": "apply", "receipt": {"migrationId": "m"},
      "maintenance": {"released": False, "error": "PermissionError: in use"}},
     "new", ["maintenance was not released (PermissionError: in use)",
             "the migration completed; the 'new' footprint is selected",
             "migrate --rollback --detach"], ["services were restarted"]),
    ({"outcome": "failed", "mode": "apply", "resumeError": "RuntimeError: vault start exited 5",
      "steps": [{"step": "resume", "result": {"started": []}, "error": "vault start exited 5"}]},
     "legacy", ["restarting its services failed: RuntimeError: vault start exited 5"],
     ["services were restarted"]),
    ({"outcome": "failed", "mode": "apply", "steps": [RESUMED]},
     "legacy", ["the outgoing footprint stays selected and its services were restarted"], []),
    ({"outcome": "failed", "mode": "rollback", "steps": [RESUMED]},
     "new", ["the outgoing footprint stays selected and its services were restarted"], []),
    ({"outcome": "failed", "mode": "apply"},
     "legacy", ["the outgoing footprint stays selected; no services were stopped"],
     ["services were restarted"]),
    ({"outcome": "failed", "mode": "apply", "steps": [RESUMED]},
     "new", ["the 'new' footprint is selected", "inspect the journal"],
     ["services were restarted"]),
    ({"outcome": "failed", "mode": "apply", "steps": [RESUMED]},
     None, ["the selector could not be read", "inspect the journal"],
     ["services were restarted"]),
    ({"outcome": "failed", "resumeSkipped": "switch-committed", "steps": [
        {"step": "keep", "result": {"started": []},
         "error": "StepFailed: agent-vault start exited 5"}]},
     "new", ["incoming footprint stays", "starting its services failed",
             "migrate --rollback --detach"], ["migrate --apply"]),
    # A kept rollback leaves the legacy footprint selected: only an apply returns.
    ({"outcome": "failed", "mode": "rollback", "resumeSkipped": "switch-committed"},
     "legacy", ["incoming footprint stays", "migrate --apply --detach"], ["--rollback"]),
    # A drain that timed out, then a restart that failed: the services are still down.
    ({"outcome": "stopped-before-copy", "mode": "apply",
      "resumeError": "StepFailed: agent-dispatch _ensure-coordinator exited 4"},
     "legacy", ["restarting the stopped services failed (StepFailed: agent-dispatch",
                "they stay down", "end the listed holders"], []),
    ({"outcome": "stopped-before-copy", "mode": "apply"},
     "legacy", ["nothing was copied or switched: end the listed holders"], ["stay down"]),
])
def test_receipt_advice_follows_what_actually_happened(
    result: dict[str, Any], selector: str | None, present: list[str], absent: list[str],
) -> None:
    advice = " | ".join(detaching.summarize(result, selector)["advice"])

    for text in present:
        assert text in advice
    for text in absent:
        assert text not in advice


HOSTED = {"step": "quiesce", "result": {"stopped": [], "waitingFor": [], "notes": [], "sessions": {
    "found": [
        {"project": "demo", "worktreeId": "abc", "path": "/w/abc", "sessionId": "s-1",
         "mux": "wt-abc", "invoker": False, "observed": True, "head": "s-1",
         "liveSessionIds": ["s-1"]},
        {"project": "demo", "worktreeId": "def", "path": "/w/def", "sessionId": "s-2",
         "mux": "wt-def", "invoker": True, "observed": True, "head": "s-2",
         "liveSessionIds": ["s-2"]},
    ],
    "stopped": ["abc"], "errors": ["def: restart exited 2"],
}}}
# Each manual resume follows the worktree's head, the resume that replays its saved
# profile, refused unless that head is still the stopped conversation.
RESUME_ABC = "agent-worktrees --project demo embody --worktree-id abc --resume-head --expect-head s-1"
RESUME_DEF = "agent-worktrees --project demo embody --worktree-id def --resume-head --expect-head s-2"


@pytest.mark.parametrize(("result", "present", "absent"), [
    ({"outcome": "applied", "steps": [HOSTED, {"step": "relaunch", "result": {
        "relaunched": [{"worktreeId": "abc", "sessionId": "s-1"}],
        "failed": [{"worktreeId": "def", "error": "embody exited 3", "manual": RESUME_DEF}]},
        "error": "StepFailed: def: embody exited 3"}],
      "relaunchError": "StepFailed: def: embody exited 3"},
     [f"resume each session that did not relaunch: {RESUME_DEF}", "migrate --rollback"],
     [RESUME_ABC]),
    ({"outcome": "failed", "steps": [HOSTED], "relaunchSkipped": "maintenance-not-released",
      "maintenance": {"released": False, "error": "PermissionError: in use"}},
     ["not relaunched while maintenance is held", RESUME_ABC, RESUME_DEF], []),
    ({"outcome": "failed", "resumeSkipped": "switch-committed", "steps": [HOSTED],
      "relaunchSkipped": "keep-failed"},
     ["not relaunched since the incoming footprint's services did not start", RESUME_ABC], []),
    ({"outcome": "failed", "mode": "apply", "relaunchSkipped": "handoff-failed",
      "steps": [HOSTED, {"step": "handoff", "error": "RuntimeError: ensure exited 1"}]},
     ["not relaunched since handing the Manager daemon back failed",
      "'worktree-manager mux-daemon ensure' first", RESUME_ABC, RESUME_DEF], []),
    ({"outcome": "failed", "relaunchSkipped": "stop-unsettled", "unsettledStops": ["def"],
      "steps": [HOSTED]},
     ["not relaunched since a stop could not be confirmed ended",
      "'agent-worktrees ... restart' process remains for def", RESUME_ABC, RESUME_DEF], []),
    ({"outcome": "applied", "steps": [HOSTED], "relaunchError": "OSError: no launcher"},
     ["relaunching sessions failed (OSError: no launcher)", RESUME_ABC, RESUME_DEF], []),
    ({"outcome": "applied", "steps": [HOSTED, {"step": "relaunch", "result": {
        "relaunched": [{"worktreeId": "abc"}, {"worktreeId": "def"}], "failed": []}}]},
     [], ["resume each", "not relaunched"]),
])
def test_receipt_names_stopped_sessions_and_how_to_resume_them(
    result: dict[str, Any], present: list[str], absent: list[str],
) -> None:
    summary = detaching.summarize(result, "new")
    advice = " | ".join(summary["advice"])

    assert summary["sessionsStopped"] == ["abc"]
    relaunch: dict[str, Any] = next(
        (step["result"] for step in result["steps"] if step["step"] == "relaunch"), {})
    assert summary["relaunched"] == relaunch.get("relaunched", [])
    assert summary["relaunchFailed"] == relaunch.get("failed", [])
    for text in present:
        assert text in advice
    for text in absent:
        assert text not in advice


def test_the_runner_is_a_resident_durable_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_procutil
    from agent_procutil import daemon_instances

    calls: list[tuple[str, dict[str, Any]]] = []

    class Spawned:
        pid = 4321

    def recorder(name: str) -> Any:
        def spawn(argv: list[str], **kwargs: Any) -> Spawned:
            calls.append((name, kwargs))
            return Spawned()
        return spawn

    # Neither recorder launches anything.
    monkeypatch.setattr(agent_procutil, "spawn_daemon", recorder("spawn_daemon"))
    monkeypatch.setattr(daemon_instances, "spawn_finite_worker", recorder("spawn_finite_worker"))
    monkeypatch.setattr(process_census, "start_ticks", lambda pid: 77 if pid == 4321 else None)

    spawned = detaching.spawn_runner(
        ["python", "-c", "pass"], {}, tmp_path, tmp_path / "runner.log",
    )

    # The birth is read while the launch still pins the PID, so a reused PID never matches.
    assert spawned == (4321, 77)
    assert [name for name, _kwargs in calls] == ["spawn_daemon"]
    kwargs = calls[0][1]
    assert kwargs["instance"].lifecycle == "resident"
    assert kwargs["instance"].service == "worktree-manager-footprint-migrate"
    assert kwargs["breakaway"] is True and kwargs["contained_fallback"] is False
    assert kwargs["console_children"] is True


def test_the_runner_admits_its_daemon_instance_before_migrating(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    events: list[str] = []

    @contextmanager
    def admit(service: str, **kwargs: Any) -> Any:
        events.append(f"admit {service} {kwargs['purpose']}")
        yield None
        events.append("release")

    def run(home: Path, invoker: int, migrate: Any, **kwargs: Any) -> dict[str, Any]:
        events.append(f"run {invoker}")
        return {"outcome": "applied"}

    monkeypatch.setattr(detaching, "admit_daemon_instance", admit)
    monkeypatch.setattr(detaching, "run", run)

    result = detaching.runner_entry(home, 4242, lambda progress: {})

    assert result == {"outcome": "applied"}
    assert events == [
        "admit worktree-manager-footprint-migrate production", "run 4242", "release",
    ]


def test_runner_command_runs_the_same_manager_without_pinned_roots(
    home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(home / ".worktree-manager"))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(["source-tree", "", str(home)]))
    monkeypatch.chdir(tmp_path)

    command, env = detaching.runner_command(["--apply"])

    assert command[-5:] == ["-m", "worktree_manager", "footprint", "migrate", "--apply"]
    # The runner starts in its own directory, so relative entries are anchored here.
    assert env["PYTHONPATH"].split(os.pathsep) == [
        str(tmp_path / "source-tree"), str(tmp_path), str(home),
    ]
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


def test_detach_anchors_a_local_source_here_and_keeps_remote_urls(
    home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    legacy_profile(home)
    monkeypatch.delenv("WORKTREE_MANAGER_SOURCE_ANCHOR", raising=False)
    monkeypatch.chdir(tmp_path)
    launched: list[dict[str, Any]] = []

    def launch(home: Path, **kwargs: Any) -> dict[str, Any]:
        launched.append(kwargs)
        return {"outcome": "detached"}

    monkeypatch.setattr(detaching, "launch", launch)
    options = {"owner_session": "session-1", "drain_timeout": 5.0, "enumerator": lambda: []}
    for source in (".", "https://example.invalid/repo.git"):
        args = migration._parser().parse_args(
            ["migrate", "--apply", "--detach", "--source", source, "--ref", "dev"],
        )
        migration._detach(home, args, FakeSteps(home), options)

    # The runner starts in its own directory, so '.' must already name this checkout.
    assert launched[0]["arguments"][-4:] == ["--source", str(tmp_path.resolve()), "--ref", "dev"]
    assert launched[1]["arguments"][-4:] == [
        "--source", "https://example.invalid/repo.git", "--ref", "dev",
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
