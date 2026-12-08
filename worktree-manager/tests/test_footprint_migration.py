"""footprint migrate moves durable state between footprints, journaled and reversible."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from _footprint_migration_fixtures import (
    FakeSteps,
    assert_completion_notice,
    database,
    detached_from_test,
    isolate_home,
    legacy_profile,
    nothing_running,
    rows,
    run,
    start_holder,
    stop_holder,
    tree,
    write,
)

from worktree_manager import footprint_migration as migration


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return isolate_home(tmp_path, monkeypatch)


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


def test_held_writer_stops_apply_before_copy_with_nothing_changed(home: Path) -> None:
    legacy_profile(home)
    suite = home / ".copilot-extensions"
    before = tree(home)
    steps = FakeSteps(home)
    holder = start_holder(home / ".agent-dispatch" / "tasks.sqlite3")
    try:
        result: dict[str, Any] = migration.apply(
            home, steps, owner_session="session-1", drain_timeout=1.0, drain_interval=0.1,
            enumerator=detached_from_test(holder),
        )
    finally:
        stop_holder(holder)

    assert result["outcome"] == "stopped-before-copy", result
    assert holder.pid in [found["pid"] for found in result["holders"]]
    assert steps.calls == ["preflight", "stage", "quiesce", "resume"]
    # Stopped sessions come back on the outgoing footprint that is still selected.
    assert steps.relaunches == [("stopped-before-copy", False)]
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
    holder = start_holder(suite / "apps" / "agent-dispatch" / "tasks.sqlite3")
    try:
        result: dict[str, Any] = migration.rollback(
            home, steps, owner_session="session-2", drain_timeout=1.0, drain_interval=0.1,
            enumerator=detached_from_test(holder),
        )
    finally:
        stop_holder(holder)

    assert result["outcome"] == "stopped-before-copy", result
    assert holder.pid in [found["pid"] for found in result["holders"]]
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
    assert steps.relaunches == []
    assert tree(home) == before


def selected(home: Path) -> dict[str, Any]:
    path = home / ".copilot-extensions" / "footprint-migration" / "selected.json"
    value: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return value


def test_sessions_relaunch_after_release_and_the_selection_is_marked(home: Path) -> None:
    legacy_profile(home)
    steps = FakeSteps(home)

    applied = run(migration.apply, home, steps)

    assert applied["outcome"] == "applied", applied
    # (outcome, maintenance still held): relaunched only once agent work may resume.
    assert steps.relaunches == [("applied", False)]
    assert steps.calls[-1] == "verify"
    marker = selected(home)
    assert (marker["migrationId"], marker["direction"], marker["selector"], marker["state"]) == (
        applied["migrationId"], "legacy-to-new", "new", "applied",
    )

    rolled = run(migration.rollback, home, steps, owner="session-2")

    assert rolled["outcome"] == "rolled-back", rolled
    assert steps.relaunches[-1] == ("rolled-back", False)
    marker = selected(home)
    assert (marker["migrationId"], marker["direction"], marker["selector"]) == (
        rolled["migrationId"], "new-to-legacy", "legacy",
    )


def test_a_failed_relaunch_is_reported_without_failing_the_migration(home: Path) -> None:
    legacy_profile(home)
    steps = FakeSteps(home, relaunch_error=RuntimeError("abc: embody exited 3"))

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "applied", result
    assert result["relaunchError"] == "RuntimeError: abc: embody exited 3"
    assert_completion_notice(home, result, "session-1")


def test_an_unwritten_selection_marker_is_reported_and_journaled(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import footprint_migration_detach as detaching

    legacy_profile(home)
    write_json = migration._atomic_json

    def refuse_marker(path: Path, value: dict[str, Any]) -> None:
        if path.name == "selected.json":
            raise PermissionError(13, "Permission denied")
        write_json(path, value)

    monkeypatch.setattr(migration, "_atomic_json", refuse_marker)

    applied = run(migration.apply, home, FakeSteps(home))

    # The switch is committed; only the stale-footprint guard is missing.
    assert applied["outcome"] == "applied", applied
    error = "PermissionError: [Errno 13] Permission denied"
    assert applied["selectionMarkerError"] == error
    receipt = json.loads(Path(applied["receipt"]).read_text(encoding="utf-8"))
    assert receipt["selectionMarkerError"] == error
    recorded = json.loads(Path(applied["journal"]).read_text(encoding="utf-8"))
    assert recorded["selectionMarkerError"] == error
    advice = " | ".join(detaching.summarize(applied, "new")["advice"])
    assert "selected.json could not be written" in advice


def test_sessions_stay_stopped_while_maintenance_is_held(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)

    def refuse(self: migration.Maintenance) -> dict[str, Any]:
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(migration.Maintenance, "release", refuse)
    steps = FakeSteps(home)

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "failed", result
    assert result["relaunchSkipped"] == "maintenance-not-released"
    assert steps.relaunches == []


def test_sessions_stay_stopped_when_the_kept_footprint_is_not_whole(home: Path) -> None:
    legacy_profile(home)
    steps = FakeSteps(
        home, problems=({"reason": "launcher-missing"},),
        unswitch_error=RuntimeError("service would not stop"),
        keep_error=RuntimeError("agent-dispatch _ensure-coordinator exited 3"),
    )

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "failed", result
    assert result["relaunchSkipped"] == "keep-failed"
    assert "exited 3" in result["keepError"]
    assert steps.relaunches == []
    marker = selected(home)
    assert (marker["selector"], marker["state"]) == ("new", "switched")


def test_sessions_stay_stopped_when_the_manager_is_not_handed_back(home: Path) -> None:
    legacy_profile(home)
    steps = FakeSteps(
        home, problems=({"reason": "launcher-missing"},),
        restored_error=RuntimeError("worktree-manager mux-daemon ensure exited 1"),
    )

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "failed", result
    assert migration.read_selector(home) == "legacy"
    assert steps.calls[-2:] == ["restored", "resume"]
    assert result["relaunchSkipped"] == "handoff-failed"
    assert "ensure exited 1" in result["handoffError"]
    assert steps.relaunches == []


def test_plan_is_read_only_and_real_apply_refuses_a_missing_footprint(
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
    assert plan["receivers"] == []

    missing = home.parent / "no-footprint"
    assert migration.main([
        "migrate", "--apply", "--owner-session", "session-1", "--footprint", str(missing),
    ]) == 2
    refused = json.loads(capsys.readouterr().out)
    assert refused["outcome"] == "refused"
    assert {"step": "stage", "reason": "stage-footprint-missing",
            "path": str(missing)} in refused["refusals"]
    assert tree(home) == before
    assert not (home / ".copilot-extensions" / "maintenance.json").exists()
