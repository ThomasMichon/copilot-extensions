"""Focused regression tests for E10, E11 and E12 from the live rollback drill (#15930)."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from _footprint_migration_fixtures import isolate_home, run, write
from test_footprint_migration_receivers import (
    FakeFootprints,
    World,
    dispatch_profile,
    install_launcher,
)

from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_receivers as receivers
from worktree_manager import footprint_migration_services as services
from worktree_manager import footprint_migration_state as states
from worktree_manager.footprint_migration_processes import ProcessInfo

DISPATCH = {
    "worktree-manager": ("0.9.16", ("worktree-manager",)),
    "agent-dispatch": ("0.5.3", ("agent-dispatch",)),
    "agent-vault": ("0.4.0", ("agent-vault",)),
}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return isolate_home(tmp_path, monkeypatch)


def _door_name(app: str) -> str:
    return f"{app}.ps1" if os.name == "nt" else app


def test_e10_side_launcher_targets_side_door_logs_exit_code_and_fails_on_survivor(
    home: Path,
) -> None:
    """E10: receivers use side-local door + install-dir env, log exit codes, and fail if survivor."""
    dispatch_profile(home)
    # Install both legacy and new version-local doors for agent-dispatch.
    legacy_root = home / ".agent-dispatch"
    new_root = home / ".copilot-extensions" / "apps" / "agent-dispatch"
    write(legacy_root / "current-version", "0.5.0\n")
    legacy_door = write(legacy_root / "versions" / "0.5.0" / _door_name("agent-dispatch"), "legacy")
    write(new_root / "current-version", "0.5.3\n")
    new_door = write(new_root / "versions" / "0.5.3" / _door_name("agent-dispatch"), "new")
    write(home / ".local" / "bin" / _door_name("agent-dispatch"), "global")

    resolved_new, pin_new = services.side_launcher(home, "agent-dispatch", "new")
    assert resolved_new == new_door and pin_new is True
    resolved_leg, pin_leg = services.side_launcher(home, "agent-dispatch", "legacy")
    assert resolved_leg == legacy_door and pin_leg is True

    env_new = services.side_environment(
        services.scrubbed_environment({}), home, "agent-dispatch", "new", pin_root=pin_new,
    )
    assert env_new["AGENT_DISPATCH_INSTALL_DIR"] == str(new_root)
    assert env_new["AGENT_DISPATCH_ROOT"] == str(new_root)

    # run_logged appends exit code to services.log for both 0 and non-zero exits.
    log = home / "services.log"
    rc_ok = receivers.run_logged([sys.executable, "-c", "print('hello-ok')"], os.environ, 30.0, log)
    rc_bad = receivers.run_logged([sys.executable, "-c", "raise SystemExit(7)"], os.environ, 30.0, log)
    assert rc_ok == 0 and rc_bad == 7
    logged = log.read_text(encoding="utf-8")
    assert "hello-ok" in logged
    assert "-> exit 0" in logged
    assert "-> exit 7" in logged

    # If a stop receiver exits 0 without stopping the outgoing process, quiesce fails loudly.
    world = World(home)
    world.start("agent-dispatch", "legacy")
    seen_argv: list[list[str]] = []
    seen_env: list[dict[str, str]] = []

    def noop_stop(argv: Any, env: Any, _timeout: float, _log: Path) -> int:
        seen_argv.append(list(argv))
        seen_env.append(dict(env))
        return 0  # pretends to succeed while leaving agent-dispatch running

    footprints = FakeFootprints(home, DISPATCH)
    steps = world.steps(footprints)
    steps.runner = noop_stop
    result = run(migration.apply, home, steps, enumerator=world.enumerate)
    assert result["outcome"] == "failed", result
    assert "still running after stop" in result.get("error", ""), result
    assert any(str(legacy_door) in " ".join(argv) for argv in seen_argv)
    assert any(env.get("AGENT_DISPATCH_INSTALL_DIR") == str(legacy_root) for env in seen_env)


def test_e11_owed_vault_persists_configuration_prefix_and_skips_unopted_exit_3(
    home: Path,
) -> None:
    """E11: restartOptions persists vault --configuration-root; unconfigured exit 3 is advice."""
    # Part 1: journal with restart + restartOptions carries --configuration-root into switch().
    dispatch_profile(home)
    install_launcher(home, "agent-vault", "legacy agent-vault\n")
    write(home / ".copilot-extensions" / "install-footprint", "new\n")
    applied_id = "20261210T010000Z-aaaa1111"
    # Snapshot legacy launchers under applied migration so rollback can restore them.
    services.snapshot(home, ["worktree-manager", "agent-dispatch", "agent-vault"],
                      states.migration_dir(home, applied_id) / "launchers")
    config_root = str(home / "knowledge-repo")
    applied_journal = {
        "schema": states.JOURNAL_SCHEMA,
        "version": 1,
        "migrationId": applied_id,
        "sequence": 1,
        "direction": migration.FORWARD,
        "state": "switched",
        "createdAt": "2026-12-10T01:00:00Z",
        "home": str(home),
        "entries": [],
        "restart": ["agent-vault"],
        "restartOptions": {"agent-vault": ["--configuration-root", config_root]},
    }
    states.write_journal(home, applied_journal)
    assert states.owed_start_options(home, forward=False, current="next") == {
        "agent-vault": ("--configuration-root", config_root),
    }

    world = World(home)
    footprints = FakeFootprints(home, DISPATCH)
    steps = world.steps(footprints)
    rolled = run(migration.rollback, home, steps, enumerator=world.enumerate)
    assert rolled["outcome"] == "rolled-back", rolled
    assert ("agent-vault", ("--configuration-root", config_root)) in world.options, world.options

    # Part 2: legacy journal with owed agent-vault but NO restartOptions; exit 3 is non-fatal advice.
    write(home / ".copilot-extensions" / "install-footprint", "new\n")
    applied_id_2 = "20261210T020000Z-bbbb2222"
    services.snapshot(home, ["worktree-manager", "agent-dispatch", "agent-vault"],
                      states.migration_dir(home, applied_id_2) / "launchers")
    states.write_journal(home, {
        "schema": states.JOURNAL_SCHEMA,
        "version": 1,
        "migrationId": applied_id_2,
        "sequence": 2,
        "direction": migration.FORWARD,
        "state": "switched",
        "createdAt": "2026-12-10T02:00:00Z",
        "home": str(home),
        "entries": [],
        "restart": ["agent-vault"],
    })
    world2 = World(home)
    world2.failures[("agent-vault", "start")] = 3  # missing repository context / not opted in
    steps2 = world2.steps(footprints)
    rolled2 = run(migration.rollback, home, steps2, enumerator=world2.enumerate)
    assert rolled2["outcome"] == "rolled-back", rolled2
    switch_step = next(step for step in rolled2["steps"] if step["step"] == "switch")
    assert any("exit 3" in note for note in switch_step["result"].get("notes", []))


def test_e12_plan_refuses_incoming_bridge_daemon_before_rollback(home: Path) -> None:
    """E12: plan censuses incoming-side writers (like legacy bridge daemon) and refuses."""
    dispatch_profile(home)
    write(home / ".copilot-extensions" / "install-footprint", "new\n")
    applied_id = "20261210T030000Z-cccc3333"
    services.snapshot(home, ["worktree-manager", "agent-dispatch"],
                      states.migration_dir(home, applied_id) / "launchers")
    states.write_journal(home, {
        "schema": states.JOURNAL_SCHEMA,
        "version": 1,
        "migrationId": applied_id,
        "sequence": 1,
        "direction": migration.FORWARD,
        "state": "applied",
        "createdAt": "2026-12-10T03:00:00Z",
        "home": str(home),
        "entries": [],
    })
    # Legacy (incoming) agent-bridge daemon is running and recorded in ~/.agent-bridge/agent-bridge.pid.
    write(home / ".agent-bridge" / "agent-bridge.pid", "29616\n")
    world = World(home)
    world.running["incoming-bridge"] = ProcessInfo(
        pid=29616, parent=1,
        exe=r"C:\Python311\python.exe",
        cmdline='python.exe -m agent_bridge start --port 41234',
    )
    footprints = FakeFootprints(home, DISPATCH)
    steps = world.steps(footprints)

    planned = run(migration.plan, home, steps, enumerator=world.enumerate)
    assert planned["ready"] is False, planned
    incoming_refusals = [r for r in planned["refusals"] if r["reason"] == "incoming-writers-running"]
    assert len(incoming_refusals) == 1, planned["refusals"]
    assert incoming_refusals[0]["holders"][0]["pid"] == 29616
    assert incoming_refusals[0]["holders"][0]["class"] == "bridge-daemon"
    assert planned["incomingReceivers"][0]["pid"] == 29616

    # Once the incoming bridge daemon stops, the plan becomes ready.
    del world.running["incoming-bridge"]
    ready = run(migration.plan, home, steps, enumerator=world.enumerate)
    assert ready["ready"] is True, ready
    assert "incomingReceivers" not in ready


def test_side_environment_pins_home_for_vault_and_index(home: Path) -> None:
    """side_environment pins AGENT_VAULT_HOME and AGENT_INDEX_HOME alongside _ROOT/_INSTALL_DIR."""
    for app, prefix in (("agent-vault", "AGENT_VAULT"), ("agent-index", "AGENT_INDEX")):
        expected = str(home / ".copilot-extensions" / "apps" / app)
        env = services.side_environment(
            services.scrubbed_environment({f"{prefix}_HOME": str(home / f".{app}")}),
            home, app, "new", pin_root=True,
        )
        assert env[f"{prefix}_HOME"] == expected
        assert env[f"{prefix}_ROOT"] == expected
        assert env[f"{prefix}_INSTALL_DIR"] == expected


def test_surviving_service_honors_configured_drain_timeout_for_delayed_shutdown(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Delayed shutdown beyond 2s succeeds when within drain_timeout; permanent survivor fails."""
    dispatch_profile(home)
    world = World(home)
    world.start("agent-dispatch", "legacy")
    polls = {"count": 0}
    clock = {"now": 100.0}

    def fake_monotonic() -> float:
        return clock["now"]

    def fake_sleep(seconds: float) -> None:
        clock["now"] += seconds
        polls["count"] += 1
        # Simulate a legitimate 3-second shutdown (past the old 2.0s cap).
        if clock["now"] >= 103.0:
            world.running.clear()

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    footprints = FakeFootprints(home, DISPATCH)
    steps = world.steps(footprints)
    steps.runner = lambda _argv, _env, _timeout, _log: 0
    ctx = migration.Context(
        home=home, direction=migration.FORWARD, state=states.build_map(home),
        migration_id="m-delay", enumerator=world.enumerate,
        drain_timeout=10.0, drain_interval=1.0,
    )
    assert steps._surviving_service(ctx, "agent-dispatch", outgoing=True) == []
    assert clock["now"] >= 103.0


def test_vault_start_preserves_stopped_failure_distinguishes_inactive_from_parser_and_untracks_skip(
    home: Path,
) -> None:
    """E11 edge cases: stopped vault exit 3 fails; exit 2 parser error fails; exit 2 inactive skips & untracks."""
    dispatch_profile(home)
    install_launcher(home, "agent-vault", "legacy agent-vault\n")
    footprints = FakeFootprints(home, DISPATCH)

    # 1. Previously running native-default-owner vault (empty options) failing exit 3 must NOT be skipped.
    world1 = World(home)
    world1.start("agent-vault", "legacy")
    world1.failures[("agent-vault", "start")] = 3
    steps1 = world1.steps(footprints)
    ctx1 = migration.Context(
        home=home, direction=migration.FORWARD, state=states.build_map(home),
        migration_id="m-stopped-exit3", enumerator=world1.enumerate,
    )
    steps1.stopped = ["agent-vault"]
    done1, failures1, advice1 = steps1._attempt_start(ctx1, ["agent-vault"], side="new")
    assert done1 == [] and advice1 == []
    assert any("exited 3" in f for f in failures1)
    assert "agent-vault" in steps1.started

    # 2. Exit 2 WITHOUT inactive message (e.g., argparse error) must NOT be treated as opt-out.
    steps2 = world1.steps(footprints)

    def parser_error_runner(_a: Any, _e: Any, _t: float, log: Path) -> int:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("usage: agent-vault: error: unrecognized arguments\n", encoding="utf-8")
        return 2

    steps2.runner = parser_error_runner
    ctx2 = migration.Context(
        home=home, direction=migration.FORWARD, state=states.build_map(home),
        migration_id="m-parser-exit2", enumerator=world1.enumerate,
    )
    done2, failures2, advice2 = steps2._attempt_start(ctx2, ["agent-vault"], side="new")
    assert done2 == [] and advice2 == []
    assert any("exited 2" in f for f in failures2)

    # 3. Exit 2 WITH confirmed inactive message skips as advice AND removes agent-vault from self.started.
    steps3 = world1.steps(footprints)

    def inactive_runner(_a: Any, _e: Any, _t: float, log: Path) -> int:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as handle:
            handle.write("Agent Vault is inactive; runtime activation requires enabled=true.\n")
        return 2

    steps3.runner = inactive_runner
    ctx3 = migration.Context(
        home=home, direction=migration.FORWARD, state=states.build_map(home),
        migration_id="m-inactive-exit2", enumerator=world1.enumerate,
    )
    done3, failures3, advice3 = steps3._attempt_start(ctx3, ["agent-vault"], side="new")
    assert done3 == [] and failures3 == []
    assert any("exit 2" in note for note in advice3)
    assert "agent-vault" not in steps3.started


def test_historical_owed_options_do_not_override_live_native_default_owner_vault(home: Path) -> None:
    """Historical restartOptions only apply to owed apps, never to a vault quiesce just stopped."""
    dispatch_profile(home)
    install_launcher(home, "agent-vault", "legacy agent-vault\n")
    write(home / ".copilot-extensions" / "install-footprint", "new\n")
    applied_id = "20261210T040000Z-dddd4444"
    services.snapshot(home, ["worktree-manager", "agent-dispatch", "agent-vault"],
                      states.migration_dir(home, applied_id) / "launchers")
    states.write_journal(home, {
        "schema": states.JOURNAL_SCHEMA,
        "version": 1,
        "migrationId": applied_id,
        "sequence": 1,
        "direction": migration.FORWARD,
        "state": "switched",
        "createdAt": "2026-12-10T04:00:00Z",
        "home": str(home),
        "entries": [],
        "restart": ["agent-vault"],
        "restartOptions": {"agent-vault": ["--configuration-root", str(home / "old-repo")]},
    })
    # A live native-default-owner vault (no --configuration-root in cmdline) is currently running.
    world = World(home)
    world.start("agent-vault", "new")
    footprints = FakeFootprints(home, DISPATCH)
    steps = world.steps(footprints)
    rolled = run(migration.rollback, home, steps, enumerator=world.enumerate)
    assert rolled["outcome"] == "rolled-back", rolled
    # The restarted vault must NOT have inherited the stale --configuration-root from the old journal.
    assert not any(app == "agent-vault" and opts for app, opts in world.options), world.options


def test_e10_side_launcher_resolves_legacy_dispatch_runtime_gate(home: Path) -> None:
    """Legacy Dispatch installer exposes bin/runtime-gate.{ps1,sh} (no slot-root .ps1)."""
    legacy_root = home / ".agent-dispatch"
    gate_name = "runtime-gate.ps1" if os.name == "nt" else "runtime-gate.sh"
    gate = write(legacy_root / "bin" / gate_name, "# installer runtime-gate\n")
    write(legacy_root / "current-version", "0.5.0\n")
    # Global door also exists, but side_launcher must prefer legacy bin/runtime-gate.
    write(home / ".local" / "bin" / _door_name("agent-dispatch"), "global")

    resolved, pin_root = services.side_launcher(home, "agent-dispatch", "legacy")
    assert resolved == gate
    assert pin_root is True

    env = services.side_environment(
        services.scrubbed_environment({"AGENT_DISPATCH_COMMAND_MODULE": "agent_dispatch.board_cli"}),
        home, "agent-dispatch", "legacy", pin_root=pin_root,
    )
    assert env["AGENT_DISPATCH_INSTALL_DIR"] == str(legacy_root)
    assert env["AGENT_DISPATCH_COMMAND_MODULE"] == "agent_dispatch"
    assert env["PYTHONUTF8"] == "1"

    # POSIX runtime-gate.sh is installed non-executable; launcher_argv invokes it through bash.
    sh_gate = write(legacy_root / "bin" / "runtime-gate.sh", "echo gate-ok:$1\n")
    sh_argv = services.launcher_argv(sh_gate, ("_stop-coordinator",))
    assert Path(sh_argv[0]).stem.lower() == "bash", sh_argv
    assert sh_argv[1:] == [str(sh_gate), "_stop-coordinator"]
    if os.name != "nt":
        sh_gate.chmod(0o644)
        completed = subprocess.run(sh_argv, capture_output=True, text=True, check=False)
        assert completed.returncode == 0, completed.stderr
        assert "gate-ok:_stop-coordinator" in completed.stdout


def test_e12_rollback_plan_refuses_when_incoming_service_is_already_running(home: Path) -> None:
    """E12: an already-running legacy Dispatch coordinator blocks rollback before copy_back()."""
    dispatch_profile(home)
    write(home / ".copilot-extensions" / "install-footprint", "new\n")
    applied_id = "20261210T041500Z-eeee5555"
    services.snapshot(home, ["worktree-manager", "agent-dispatch"],
                      states.migration_dir(home, applied_id) / "launchers")
    states.write_journal(home, {
        "schema": states.JOURNAL_SCHEMA,
        "version": 1,
        "migrationId": applied_id,
        "sequence": 1,
        "direction": migration.FORWARD,
        "state": "switched",
        "createdAt": "2026-12-10T04:15:00Z",
        "home": str(home),
        "entries": [],
        "restart": [],
    })
    world = World(home)
    world.start("agent-dispatch", "legacy")
    footprints = FakeFootprints(home, DISPATCH)
    steps = world.steps(footprints)

    planned = run(migration.plan, home, steps, enumerator=world.enumerate)
    assert planned["ready"] is False
    incoming_refusals = [r for r in planned["refusals"] if r["reason"] == "incoming-writers-running"]
    assert len(incoming_refusals) == 1, planned["refusals"]
    assert any(h["class"] == "service" and h["app"] == "agent-dispatch"
               for h in incoming_refusals[0]["holders"])


def test_unswitch_compensation_drain_retains_writer_leases(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Incoming plan census skips unscoped leases, but unswitch() drain retains them."""
    from worktree_manager import footprint_follow as follow

    dispatch_profile(home)
    leased_pid = 88421
    leased_proc = ProcessInfo(
        pid=leased_pid, parent=1,
        exe=r"C:\Python312\python.exe",
        cmdline='python.exe -c "shared_writer()"',
    )
    write(follow.writers_folder(home) / f"{leased_pid}.-", "{}\n")
    monkeypatch.setattr(follow, "_alive", lambda pid: pid == leased_pid)

    world = World(home)
    world.running["leased-writer"] = leased_proc
    footprints = FakeFootprints(home, DISPATCH)
    steps = world.steps(footprints)

    # 1. Plan's incoming census disables unscoped leases so an outgoing shared-interpreter
    #    lease is not misreported as an incoming-writers-running blocker.
    planned = run(migration.plan, home, steps, enumerator=world.enumerate)
    assert not [r for r in planned["refusals"] if r["reason"] == "incoming-writers-running"]

    # 2. unswitch() compensation drain retains writer leases, blocking launcher restoration
    #    while a shared-interpreter writer attributed only by its lease is still alive.
    context = migration.Context(
        home=home, direction=migration.FORWARD, state=states.build_map(home),
        migration_id="20261210T090000Z-lease111", enumerator=world.enumerate,
        drain_timeout=0.05, drain_interval=0.01,
    )
    steps.activated = True
    with pytest.raises(receivers.StepFailed) as exc_info:
        steps.unswitch(context)
    assert str(leased_pid) in str(exc_info.value)




