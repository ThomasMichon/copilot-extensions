"""footprint migrate: maintenance ownership, switch commitment and drain census safety."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from _footprint_migration_fixtures import (
    FakeSteps,
    assert_completion_notice,
    database,
    isolate_home,
    journal,
    legacy_profile,
    mode,
    rows,
    run,
    selector,
    tree,
    write,
)

from worktree_manager import application_footprints as footprints
from worktree_manager import footprint_follow as follow
from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_detach as detaching
from worktree_manager import footprint_migration_processes as processes
from worktree_manager import footprint_migration_services as services

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return isolate_home(tmp_path, monkeypatch)


@pytest.mark.parametrize("value", [b"legacy\n\n", b"new\r", b"new\r\n\r\n", b"legacy\n\r"])
def test_selector_values_the_installers_refuse_are_refused(home: Path, value: bytes) -> None:
    path = home / ".copilot-extensions" / "install-footprint"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value)

    with pytest.raises(ValueError, match="install footprint selector"):
        footprints.install_footprint(home)
    with pytest.raises(ValueError, match="install footprint selector"):
        migration.read_selector(home)


def test_manager_cli_runs_footprint_migrate(
    home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from worktree_manager.__main__ import main as manager

    assert manager(["footprint", "migrate", "--plan"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["mode"], report["direction"]) == ("plan", migration.FORWARD)


@posix_only
def test_maintenance_sidecar_journal_and_selector_are_private(home: Path) -> None:
    legacy_profile(home)
    previous = os.umask(0o022)
    try:
        steps = FakeSteps(home)
        result = run(migration.apply, home, steps)
    finally:
        os.umask(previous)

    assert result["outcome"] == "applied", result
    # The active record carries the maintenance token.
    assert steps.active_mode == 0o600
    suite = home / ".copilot-extensions"
    assert mode(suite / "footprint-migration" / result["migrationId"] / "journal.json") == 0o600
    assert mode(suite / "install-footprint") == 0o600
    assert mode(suite / "maintenance.json") == 0o600


def test_completion_notice_never_replaces_a_new_owners_record(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)
    facade = migration._installation_context()
    release = facade.release_maintenance
    other: dict[str, Any] = {}

    def release_then_another_owner_enters(**kwargs: Any) -> dict[str, Any]:
        result: dict[str, Any] = release(**kwargs)
        other.update(facade.enter_maintenance(
            scope="user", owner="someone-else", reason="their maintenance",
            expected_duration_seconds=60, os_profile=home,
        ))
        return result

    monkeypatch.setattr(facade, "release_maintenance", release_then_another_owner_enters)
    result = run(migration.apply, home, FakeSteps(home))

    assert result["outcome"] == "applied", result
    assert result["maintenance"] == {"released": True, "notice": "skipped-new-owner"}
    suite = home / ".copilot-extensions"
    assert (suite / "maintenance").exists()
    record = json.loads((suite / "maintenance.json").read_text(encoding="utf-8"))
    assert record["token"] == other["token"]
    assert record.get("status") != "complete"


def test_failed_maintenance_enrichment_releases_the_acquired_token(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)
    before = tree(home)
    write_json = migration._atomic_json

    def refuse_sidecar(path: Path, value: dict[str, Any]) -> None:
        if path.name == "maintenance.json":
            raise PermissionError(5, "Access is denied", str(path))
        write_json(path, value)

    monkeypatch.setattr(migration, "_atomic_json", refuse_sidecar)
    steps = FakeSteps(home)
    result = run(migration.apply, home, steps)

    assert result["outcome"] == "failed", result
    assert "PermissionError" in result["error"]
    assert steps.calls == ["preflight"]
    assert result["maintenance"]["released"] is True
    assert_completion_notice(home, result, "session-1")
    assert tree(home, skip=(".copilot-extensions/maintenance.json",)) == before


def test_a_migration_finished_while_waiting_for_maintenance_is_not_repeated(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)
    enter = migration.Maintenance.enter
    soak = home / ".copilot-extensions" / "apps" / "agent-dispatch" / "config.yaml"
    entered: list[migration.Maintenance] = []
    raced: dict[str, Any] = {}

    def another_apply_finishes_first(self: migration.Maintenance, expected_seconds: int) -> None:
        entered.append(self)
        if len(entered) == 1:
            # Both applies assessed "legacy"; the other one completes and its soak begins.
            raced.update(run(migration.apply, home, FakeSteps(home), owner="session-2"))
            soak.write_text("mode: soak\n", encoding="utf-8")
        enter(self, expected_seconds)

    monkeypatch.setattr(migration.Maintenance, "enter", another_apply_finishes_first)
    steps = FakeSteps(home)
    result = run(migration.apply, home, steps)

    assert raced["outcome"] == "applied", raced
    assert result["outcome"] == "refused", result
    assert result["refusals"] == [
        {"step": "maintenance", "reason": "selector-changed", "selector": "new"},
    ]
    assert steps.calls == ["preflight"]
    assert soak.read_text(encoding="utf-8") == "mode: soak\n"
    assert selector(home) == "new\n"
    assert result["maintenance"]["released"] is True
    assert not (home / ".copilot-extensions" / "maintenance").exists()


def test_failure_after_committed_switch_does_not_resume_outgoing_services(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)

    def fail_receipt(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise OSError("disk full")

    monkeypatch.setattr(migration, "_receipt", fail_receipt)
    steps = FakeSteps(home)
    result = run(migration.apply, home, steps)

    assert result["outcome"] == "failed", result
    assert result["resumeSkipped"] == "switch-committed"
    assert steps.calls == ["preflight", "stage", "quiesce", "switch", "verify"]
    assert selector(home) == "new\n"
    assert_completion_notice(home, result, "session-1")


def test_failed_verify_compensates_the_switch_before_resuming(home: Path) -> None:
    legacy_profile(home)
    steps = FakeSteps(home, problems=({"reason": "launcher-missing"},))

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "failed", result
    assert "resumeSkipped" not in result
    assert steps.calls == [
        "preflight", "stage", "quiesce", "switch", "verify", "unswitch", "restored", "resume",
    ]
    assert selector(home) == "legacy\n"
    assert journal(result)["state"] == "failed"
    assert_completion_notice(home, result, "session-1")


def test_a_failed_manager_hand_back_still_resumes_the_outgoing_services(home: Path) -> None:
    legacy_profile(home)
    steps = FakeSteps(
        home, problems=({"reason": "launcher-missing"},),
        restored_error=RuntimeError("mux-daemon ensure exited 1"),
    )

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "failed", result
    assert "resumeSkipped" not in result
    # The hand-back runs only after the selector names the outgoing side again.
    assert steps.calls[-3:] == ["unswitch", "restored", "resume"]
    assert selector(home) == "legacy\n"
    recorded = journal(result)
    assert recorded["state"] == "failed"
    assert "mux-daemon ensure exited 1" in recorded["handoffError"]
    advice = detaching.summarize(result, "legacy")["advice"]
    assert any("Manager daemon back failed" in line and "mux-daemon ensure'" in line
               for line in advice), advice
    assert_completion_notice(home, result, "session-1")


def test_failed_compensation_keeps_the_switch_and_skips_resume(home: Path) -> None:
    legacy_profile(home)
    steps = FakeSteps(
        home, problems=({"reason": "launcher-missing"},),
        unswitch_error=RuntimeError("service would not stop"),
    )

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "failed", result
    assert result["resumeSkipped"] == "switch-committed"
    # The incoming side stays selected, so its services run rather than the outgoing ones.
    assert steps.calls == [
        "preflight", "stage", "quiesce", "switch", "verify", "unswitch", "keep",
    ]
    assert selector(home) == "new\n"
    recorded = journal(result)
    assert recorded["state"] == "switched"
    assert "service would not stop" in recorded["compensationError"]


def test_incoming_writes_during_a_failed_switch_keep_the_incoming_selection(home: Path) -> None:
    legacy_profile(home)
    target = home / ".copilot-extensions" / "apps" / "agent-dispatch" / "tasks.sqlite3"
    steps = FakeSteps(
        home, on_switch=lambda: database(target, "started"),
        problems=({"reason": "launcher-missing"},),
    )

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "failed", result
    assert result["resumeSkipped"] == "switch-committed"
    # The incoming side stays selected, so its services run rather than the outgoing ones.
    assert steps.calls == [
        "preflight", "stage", "quiesce", "switch", "verify", "unswitch", "keep",
    ]
    assert selector(home) == "new\n"
    recorded = journal(result)
    assert recorded["state"] == "switched"
    assert str(target) in recorded["incomingWrites"]

    rolled = run(migration.rollback, home, FakeSteps(home))

    assert rolled["outcome"] == "rolled-back", rolled
    assert rows(home / ".agent-dispatch" / "tasks.sqlite3") == ["first", "started"]


def test_services_writing_during_switch_do_not_fail_the_copy_check(home: Path) -> None:
    legacy_profile(home)
    target = home / ".copilot-extensions" / "apps" / "agent-dispatch" / "tasks.sqlite3"
    steps = FakeSteps(home, on_switch=lambda: database(target, "started"))

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "applied", result
    assert rows(target) == ["first", "started"]
    assert selector(home) == "new\n"


def _fake(*found: processes.ProcessInfo) -> processes.Enumerator:
    return lambda: list(found)


def test_state_writing_ancestor_refuses_instead_of_escaping_the_drain(home: Path) -> None:
    legacy_profile(home)
    before = tree(home)
    host = home / ".agent-worktrees" / "bin" / "agent-worktrees.exe"
    enumerator = _fake(
        processes.ProcessInfo(
            4242, None, str(host),
            f'"{host}" run -- worktree-manager footprint migrate --apply', started=1,
        ),
        processes.ProcessInfo(os.getpid(), 4242, sys.executable, "python -m pytest", started=2),
    )
    steps = FakeSteps(home)

    result = run(migration.apply, home, steps, enumerator=enumerator)

    assert result["outcome"] == "refused", result
    hosted = [r for r in result["refusals"] if r["reason"] == "hosted-by-state-writer"]
    assert [entry["pid"] for entry in hosted[0]["processes"]] == [4242]
    assert steps.calls == ["preflight"]
    assert tree(home) == before


def test_migrate_launcher_ancestor_is_exempt(home: Path) -> None:
    legacy_profile(home)
    launcher = home / ".worktree-manager" / "bin" / "worktree-manager.exe"
    enumerator = _fake(
        processes.ProcessInfo(4242, None, str(launcher),
                              f'"{launcher}" footprint migrate --apply', started=1),
        processes.ProcessInfo(os.getpid(), 4242, sys.executable, "python", started=2),
    )

    result = run(migration.apply, home, FakeSteps(home), enumerator=enumerator)

    assert result["outcome"] == "applied", result
    excluded = result["processes"]["excluded"]
    assert [(entry["reason"], entry["pid"]) for entry in excluded] == [
        ("migration-launcher", 4242),
    ]


def test_manager_ancestor_running_another_command_is_not_exempt(home: Path) -> None:
    legacy_profile(home)
    launcher = home / ".worktree-manager" / "bin" / "worktree-manager.exe"
    enumerator = _fake(
        processes.ProcessInfo(4242, None, str(launcher), f'"{launcher}" --project demo',
                              started=1),
        processes.ProcessInfo(os.getpid(), 4242, sys.executable, "python", started=2),
    )

    result = run(migration.apply, home, FakeSteps(home), enumerator=enumerator)

    assert result["outcome"] == "refused", result
    hosted = [r for r in result["refusals"] if r["reason"] == "hosted-by-state-writer"]
    assert [entry["pid"] for entry in hosted[0]["processes"]] == [4242]


def _hosted_chain(home: Path) -> list[processes.ProcessInfo]:
    """A live hosted Copilot session whose ancestors run from the legacy footprint."""
    runtime = home / ".agent-worktrees"
    attempt = home / ".demo" / "worktrees" / "launch-attempts" / "a1" / "a1.shell"
    copilot = home / "AppData" / "Local" / "copilot" / "copilot.exe.old-4110-1"
    return [
        processes.ProcessInfo(
            4100, None, str(runtime / "psmux" / "psmux.exe"),
            f'"{runtime}\\psmux\\psmux.exe" server -s wt-1', started=1,
        ),
        processes.ProcessInfo(
            4101, 4100, "pwsh.exe",
            f'pwsh -File "{runtime}\\versions\\1.0.0\\scripts\\pane-launch.ps1" -Id a1', started=2,
        ),
        processes.ProcessInfo(
            4102, 4101, "pwsh.exe",
            f'pwsh -File "{attempt}\\launch-command.ps1" --startup-manifest '
            f'"{home}\\.demo\\pane-args\\aw-pane-1.json"', started=3,
        ),
        processes.ProcessInfo(
            4103, 4102, str(runtime / "versions" / "1.0.0" / "Scripts" / "python.exe"),
            f'python "{attempt}\\session-host-0123abcd.pyz"', started=4,
        ),
        processes.ProcessInfo(4110, 4103, str(copilot), "copilot.exe --resume 1", started=5),
        processes.ProcessInfo(os.getpid(), 4110, sys.executable, "python", started=6),
    ]


def test_live_hosted_session_ancestors_do_not_block_the_migration(home: Path) -> None:
    legacy_profile(home)
    enumerator = _fake(*_hosted_chain(home))

    result = run(migration.plan, home, FakeSteps(home), enumerator=enumerator)

    assert result["ready"], result["refusals"]
    excluded = result["processes"]["excluded"]
    # The Copilot CLI itself runs outside every migrated root, so it is never a candidate.
    assert sorted(entry["pid"] for entry in excluded if entry["reason"] == "hosted-session") == [
        4100, 4101, 4102, 4103,
    ]
    assert result["processes"]["holders"] == []


@pytest.mark.parametrize("argv0", ["copilot.exe", "copilot", "copilot.exe.old-4110-1"])
def test_a_self_updated_copilot_binary_is_still_a_hosted_session(argv0: str) -> None:
    process = processes.ProcessInfo(1, None, f"C:\\tools\\{argv0}", f"{argv0} --resume 1")
    assert services.hosted_session(process)
    other = processes.ProcessInfo(2, None, "C:\\tools\\copilotx.exe", "copilotx.exe")
    assert not services.hosted_session(other)


@pytest.mark.parametrize("wrapped", [
    "psmux", "{home}/.agent-worktrees/psmux/psmux.exe server -s wt-1",
])
def test_state_writer_above_a_hosted_session_still_refuses(home: Path, wrapped: str) -> None:
    # The wrapper runs agent-worktrees; the psmux it names is only an argument.
    legacy_profile(home)
    host = home / ".agent-worktrees" / "bin" / "agent-worktrees.exe"
    chain = _hosted_chain(home)
    chain[0] = processes.ProcessInfo(4100, 4099, chain[0].exe, chain[0].cmdline, started=1)
    wrapper = processes.ProcessInfo(
        4099, None, str(host), f'"{host}" run -- {wrapped.format(home=home.as_posix())}',
        started=0,
    )
    enumerator = _fake(wrapper, *chain)

    result = run(migration.plan, home, FakeSteps(home), enumerator=enumerator)

    assert not services.hosted_session(wrapper)
    hosted = [r for r in result["refusals"] if r["reason"] == "hosted-by-state-writer"]
    assert [entry["pid"] for entry in hosted[0]["processes"]] == [4099]


def test_writer_waiting_on_the_write_fence_is_not_a_holder(home: Path) -> None:
    # Only a live registration at the raised fence, made by the same process
    # incarnation, excuses a writer: a reused PID, another migration's marker or a
    # malformed marker leaves it a holder.
    legacy_profile(home)
    hook = home / ".agent-worktrees" / "versions" / "1.0.0" / "Scripts" / "python.exe"
    follow.raise_fence(home, "m1", 60)
    markers = home / ".copilot-extensions" / "footprint-migration" / "fence-waiters"
    markers.mkdir(parents=True, exist_ok=True)
    for pid, text in [(4300, "m1 11\n"), (4302, "m1 99\n"), (4303, "m0 14\n"), (4304, "")]:
        (markers / str(pid)).write_text(text, encoding="ascii")
    enumerator = _fake(*[
        processes.ProcessInfo(pid, None, str(hook), f'"{hook}" -m agent_worktrees hook',
                              started=pid - 4289)
        for pid in (4300, 4301, 4302, 4303, 4304)
    ])

    result = run(migration.plan, home, FakeSteps(home), enumerator=enumerator)

    excluded = result["processes"]["excluded"]
    assert [(entry["reason"], entry["pid"]) for entry in excluded] == [("fence-waiting", 4300)]
    assert sorted(entry["pid"] for entry in result["processes"]["holders"]) == [
        4301, 4302, 4303, 4304,
    ]


def test_without_a_raised_fence_no_registered_waiter_is_excused(home: Path) -> None:
    legacy_profile(home)
    hook = home / ".agent-worktrees" / "versions" / "1.0.0" / "Scripts" / "python.exe"
    markers = home / ".copilot-extensions" / "footprint-migration" / "fence-waiters"
    markers.mkdir(parents=True)
    (markers / "4300").write_text("m1 11\n", encoding="ascii")
    enumerator = _fake(processes.ProcessInfo(
        4300, None, str(hook), f'"{hook}" -m agent_worktrees hook', started=11,
    ))

    result = run(migration.plan, home, FakeSteps(home), enumerator=enumerator)

    assert result["processes"]["excluded"] == []
    assert [entry["pid"] for entry in result["processes"]["holders"]] == [4300]


@pytest.mark.parametrize("kind", ["unreadable", "invalid-text", "invalid-pid"])
def test_plan_and_status_report_fence_failure_without_changing_it(home: Path, kind: str) -> None:
    legacy_profile(home)
    path = follow.folder(home) / "fence"
    payload = "invalid fence" if kind == "invalid-text" else "9999999999 9999999999 m-1"
    if kind == "unreadable":
        path.mkdir(parents=True)
    else:
        path.parent.mkdir(parents=True)
        path.write_text(payload, encoding="ascii")

    report = run(migration.plan, home, FakeSteps(home), enumerator=_fake())
    status = detaching.status(home, enumerator=_fake())

    assert not report["ready"]
    assert report["writeFence"] == status["writeFence"]
    state = kind.split("-")[0]
    assert report["writeFence"]["state"] == state
    assert report["writeFence"]["path"] == str(path)
    assert any(r["reason"] == f"fence-{state}" for r in report["refusals"])
    if kind == "unreadable":
        assert report["writeFence"]["error"] and path.is_dir()
    else:
        assert path.read_text("ascii") == payload
        if kind == "invalid-pid":
            assert report["writeFence"]["error"] == "unsupported fence owner PID"
            assert follow.fence_active(home)


def test_a_leased_writer_under_a_shared_interpreter_is_a_holder(home: Path) -> None:
    # A hook running a payload script under a PATH interpreter names no migrated
    # root; the lease it took before reading the fence makes it a holder unless it
    # parked at the fence. A lease names an incarnation: a reused PID is not held.
    legacy_profile(home)
    python = home / "tools" / "python.exe"
    script = home / ".copilot" / "installed-plugins" / "aw" / "scripts" / "nudge_status.py"
    leases = follow.writers_folder(home)
    leases.mkdir(parents=True)
    names = ["4400.7", "4401.-", "4402.99", "4404.11"]
    for name in names:
        (leases / name).touch()
    follow.raise_fence(home, "m1", 60)
    markers = home / ".copilot-extensions" / "footprint-migration" / "fence-waiters"
    markers.mkdir(parents=True, exist_ok=True)
    (markers / "4404").write_text("m1 11\n", encoding="ascii")
    enumerator = _fake(*[
        processes.ProcessInfo(pid, None, str(python), f'"{python}" "{script}"', started=pid - 4393)
        for pid in (4400, 4401, 4402, 4403, 4404)
    ])

    result = run(migration.plan, home, FakeSteps(home), enumerator=enumerator)

    assert sorted(entry["pid"] for entry in result["processes"]["holders"]) == [4400, 4401]
    assert [(entry["reason"], entry["pid"]) for entry in result["processes"]["excluded"]] == [
        ("fence-waiting", 4404),
    ]
    # Unscoped profile-wide writer leases must never trip the incoming-only refusal.
    assert not any(r["reason"] == "incoming-writers-running" for r in result["refusals"])
    # A plan only reads.
    assert sorted(os.listdir(leases)) == names


def test_plan_refuses_an_unreadable_writer_lease_directory(home: Path) -> None:
    legacy_profile(home)
    directory = follow.writers_folder(home)
    write(directory, "not a directory\n")

    report = run(migration.plan, home, FakeSteps(home), enumerator=_fake())

    assert not report["ready"]
    assert report["processes"] is None
    assert any(r["reason"] == "writer-lease-scan-failed" for r in report["refusals"])
    assert directory.read_text(encoding="utf-8") == "not a directory\n"


def test_a_writer_lease_scan_failure_during_drain_stops_before_copy(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)
    directory = follow.writers_folder(home)
    directory.mkdir(parents=True)
    original = os.listdir

    def listdir(path: Any = ".") -> list[str]:
        if path == directory and follow.fence_active(home):
            raise PermissionError("fixture cannot read leases")
        return original(path)

    monkeypatch.setenv("WSL_DISTRO_NAME", "Synthetic-Footprint-Test")
    monkeypatch.setattr(os, "listdir", listdir)
    steps = FakeSteps(home)
    result = run(migration.apply, home, steps, enumerator=_fake())

    assert result["outcome"] == "stopped-before-copy"
    assert result["reason"] == "writer-lease-scan-failed"
    assert steps.calls == ["preflight", "stage", "quiesce", "resume"]
    assert migration.read_selector(home) == "legacy"
    assert not follow.fence_active(home)


def test_a_migration_drains_leased_writers_and_prunes_only_exited_leases(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WSL_DISTRO_NAME", "Synthetic-Footprint-Test")
    legacy_profile(home)
    python = home / "tools" / "python.exe"
    leases = follow.writers_folder(home)
    leases.mkdir(parents=True)
    for name in ("4400.7", "4401.5", "4402.-", "4403.8"):
        (leases / name).touch()
    # 4401's PID now runs a later process and 4403 exited.
    live = {os.getpid(): follow.started_token(), 4400: "7", 4401: "6", 4402: "-"}
    monkeypatch.setattr(follow, "_alive", lambda pid: pid in live)
    monkeypatch.setattr(follow, "started_token", lambda pid=None: live.get(pid, "-"))
    enumerator = _fake(*[
        processes.ProcessInfo(pid, None, str(python), f'"{python}" hook.py', started=started)
        for pid, started in ((4400, 7), (4401, 6), (4402, None))
    ])
    steps = FakeSteps(home)

    result = run(migration.apply, home, steps, enumerator=enumerator)

    assert result["outcome"] == "stopped-before-copy", result
    assert sorted(holder["pid"] for holder in result["holders"]) == [4400, 4402]
    assert sorted(os.listdir(leases)) == ["4400.7", "4402.-"]
    assert steps.calls == ["preflight", "stage", "quiesce", "resume"]


@pytest.mark.parametrize("relation", ["reused-parent-pid", "reused-ancestor-pid"])
def test_reused_pid_never_hides_a_live_writer(home: Path, relation: str) -> None:
    legacy_profile(home)
    daemon = home / ".agent-dispatch" / "bin" / "agent-dispatch.exe"
    me = os.getpid()
    if relation == "reused-parent-pid":
        # A detached daemon whose dead launcher's PID now belongs to this process.
        found = (
            processes.ProcessInfo(me, None, sys.executable, "python", started=500),
            processes.ProcessInfo(777, me, str(daemon), "agent-dispatch serve", started=100),
        )
    else:
        # This process's dead parent's PID now belongs to a daemon started later.
        found = (
            processes.ProcessInfo(me, 777, sys.executable, "python", started=500),
            processes.ProcessInfo(777, None, str(daemon), "agent-dispatch serve", started=900),
        )
    before = tree(home)
    steps = FakeSteps(home)

    result = run(migration.apply, home, steps, enumerator=_fake(*found))

    assert result["outcome"] == "stopped-before-copy", result
    assert [holder["pid"] for holder in result["holders"]] == [777]
    assert steps.calls == ["preflight", "stage", "quiesce", "resume"]
    assert tree(home, skip=(".copilot-extensions/maintenance.json",)) == before


def test_census_judges_the_program_a_process_runs_not_paths_its_arguments_name(
    tmp_path: Path,
) -> None:
    ssh, manager = tmp_path / ".agent-ssh", tmp_path / ".worktree-manager"
    wrapper = str(tmp_path / ".agent-worktrees" / "bin" / "agent-worktrees.exe")
    carrier = str(ssh / "bin" / "agent-ssh-carrier.exe")
    python = str(tmp_path / "python" / "python.exe")
    bootstrap = str(manager / "versions" / "0.7.0" / ".runtime-bootstrap" / "runtime_launcher.py")
    daemon = f'"{python}" -I -S -B -X utf8 "{bootstrap}" -m worktree_manager mux-daemon run'
    found = _fake(
        processes.ProcessInfo(11, None, carrier, f'"{carrier}" serve'),
        processes.ProcessInfo(12, None, python, daemon),
        processes.ProcessInfo(21, None, wrapper, f'"{wrapper}" run -- "{carrier}" serve'),
        processes.ProcessInfo(22, None, wrapper, f'"{wrapper}" run -- {daemon}'),
        processes.ProcessInfo(23, None, python, f'"{python}" -c "import time" "{carrier}"'),
    )

    result = processes.census(
        [tmp_path / ".agent-worktrees", ssh, manager], protected=[ssh],
        manager_daemon_roots=[manager], enumerator=found, self_pid=1,
    )

    assert [(reason, process.pid) for reason, process in result.excluded] == [
        ("protected-ssh-carrier", 11), ("manager-daemon", 12),
    ]
    assert [process.pid for process in result.holders] == [21, 22, 23]


@pytest.mark.parametrize(("cmdline", "expected"), [
    ('"{python}" -I "{bootstrap}" -m worktree_manager footprint migrate --apply', True),
    ('"{python}" -I "{bootstrap}" -m worktree_manager mux-daemon run', False),
    ("agent-worktrees run -- python -m worktree_manager footprint migrate", False),
])
def test_migrate_launcher_is_recognized_through_the_runtime_bootstrap(
    tmp_path: Path, cmdline: str, expected: bool,
) -> None:
    python = str(tmp_path / "python" / "python.exe")
    bootstrap = str(tmp_path / "v" / ".runtime-bootstrap" / "runtime_launcher.py")
    process = processes.ProcessInfo(
        7, None, python, cmdline.format(python=python, bootstrap=bootstrap),
    )

    assert processes.launches_migration(process) is expected