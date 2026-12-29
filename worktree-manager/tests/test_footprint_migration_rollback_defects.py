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


@pytest.mark.skipif(sys.platform != "linux", reason="Linux scoped script receipts")
@pytest.mark.parametrize("after_plan", [False, True])
def test_rollback_keeps_application_reader_until_scoped_attempt_is_retired(
    home: Path, monkeypatch: pytest.MonkeyPatch, after_plan: bool,
) -> None:
    dispatch_profile(home)
    world = World(home)
    steps = world.steps(FakeFootprints(home, DISPATCH))
    applied = run(migration.apply, home, steps, enumerator=world.enumerate)
    assert applied["outcome"] == "applied", applied
    scope = home / ".copilot-extensions" / "apps" / "agent-dispatch" / "run"
    receipt_dir = scope / "script-worker-scopes" / ("a" * 32)
    payload = receipt_dir / "task.json"
    rollback = world.steps(FakeFootprints(home, DISPATCH))
    if after_plan:
        preflight = rollback.preflight

        def late_receipt(context: migration.Context) -> list[dict[str, Any]]:
            refusals = preflight(context)
            assert not refusals
            write(payload, "{}")
            return refusals

        monkeypatch.setattr(rollback, "preflight", late_receipt)
    else:
        write(payload, "{}")
    held = run(migration.rollback, home, rollback, enumerator=world.enumerate)
    assert held["outcome"] != "rolled-back"
    assert "Dispatch script scopes still need the application reader" in str(held)
    assert migration.read_selector(home) == "new" and payload.exists()
    payload.unlink()
    receipt_dir.rmdir()
    rollback = world.steps(FakeFootprints(home, DISPATCH))
    result = run(migration.rollback, home, rollback, enumerator=world.enumerate)
    assert result["outcome"] == "rolled-back", result
    assert migration.read_selector(home) == "legacy"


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


def test_e13_side_environment_populates_payload_root_from_launcher_or_installed_plugin(
    home: Path,
) -> None:
    """E13: side_environment populates <PREFIX>_PAYLOAD_ROOT for legacy bin/runtime-gate."""
    # 1. Extracted from global PowerShell front-door launcher (including doubled apostrophe).
    launcher_payload = home / "o'brien payloads" / "agent-dispatch"
    ps1_escaped = str(launcher_payload).replace("'", "''")
    write(launcher_payload / "plugin.json", '{"name":"agent-dispatch"}\n')
    write(
        home / ".local" / "bin" / "agent-dispatch.ps1",
        "$env:PYTHONUTF8 = '1'\n"
        "$env:AGENT_DISPATCH_COMMAND_MODULE = 'agent_dispatch'\n"
        f"$env:AGENT_DISPATCH_PAYLOAD_ROOT = '{ps1_escaped}'\n"
        "& (Join-Path 'C:\\Users\\x\\.agent-dispatch' 'bin\\runtime-gate.ps1') @args\n",
    )
    env_dispatch = services.side_environment(
        services.scrubbed_environment({}), home, "agent-dispatch", "legacy", pin_root=True,
    )
    assert env_dispatch["AGENT_DISPATCH_PAYLOAD_ROOT"] == str(launcher_payload)

    # 2. Extracted from POSIX launcher with Bash %q backslash-escaped spaces for agent-vault.
    vault_payload = home / "payload tree" / "agent-vault"
    write(vault_payload / "plugin.json", '{"name":"agent-vault"}\n')
    posix_escaped = vault_payload.as_posix().replace(" ", r"\ ")
    write(
        home / ".local" / "bin" / "agent-vault",
        f"#!/bin/sh\nexport AGENT_VAULT_PAYLOAD_ROOT={posix_escaped}\n"
        'exec bash "$AGENT_VAULT_PAYLOAD_ROOT/scripts/runtime-gate.sh" "$@"\n',
    )
    env_vault = services.side_environment(
        services.scrubbed_environment({}), home, "agent-vault", "legacy", pin_root=True,
    )
    assert Path(env_vault["AGENT_VAULT_PAYLOAD_ROOT"]) == vault_payload

    # 2b. Bash %q escaped semicolon and trailing command delimiter on the same line.
    semi_payload = home / "payload;semi tree" / "agent-vault"
    semi_payload.mkdir(parents=True)
    semi_escaped = semi_payload.as_posix().replace(" ", r"\ ").replace(";", r"\;")
    write(
        home / ".local" / "bin" / "agent-vault",
        f"#!/bin/sh\nexport AGENT_VAULT_PAYLOAD_ROOT={semi_escaped}; exec /bin/true\n",
    )
    env_semi = services.side_environment(
        services.scrubbed_environment({}), home, "agent-vault", "legacy", pin_root=True,
    )
    assert Path(env_semi["AGENT_VAULT_PAYLOAD_ROOT"]) == semi_payload

    # 2c. Bash C-locale ANSI-C $'...' octal-escaped non-ASCII path (LC_ALL=C printf '%q').
    unicode_payload = home / "payload-été" / "agent-vault"
    unicode_payload.mkdir(parents=True)
    ansi_c_path = unicode_payload.as_posix().replace("é", r"\303\251")
    write(
        home / ".local" / "bin" / "agent-vault",
        f"#!/bin/sh\nexport AGENT_VAULT_PAYLOAD_ROOT=$'{ansi_c_path}'\n",
    )
    env_ansi = services.side_environment(
        services.scrubbed_environment({}), home, "agent-vault", "legacy", pin_root=True,
    )
    assert Path(env_ansi["AGENT_VAULT_PAYLOAD_ROOT"]) == unicode_payload

    # 3. Fallback to ~/.copilot/installed-plugins/copilot-extensions/<app> when no launcher/payload-dir.
    installed_payload = home / ".copilot" / "installed-plugins" / "copilot-extensions" / "agent-bridge"
    write(installed_payload / "plugin.json", '{"name":"agent-bridge"}\n')
    env_bridge = services.side_environment(
        services.scrubbed_environment({}), home, "agent-bridge", "legacy", pin_root=True,
    )
    assert env_bridge["AGENT_BRIDGE_PAYLOAD_ROOT"] == str(installed_payload)

    # 4. E26: stale payload-dir must NOT override live launcher, current-version snapshot, or installed-plugins.
    stale_snapshot = home / ".agent-dispatch" / "snapshots" / "0.1.2-dev205"
    write(stale_snapshot / "snapshot-provenance.json", "{}\n")
    write(home / ".agent-dispatch" / "payload-dir", f"{stale_snapshot}\n")
    env_dispatch_with_stale = services.side_environment(
        services.scrubbed_environment({}), home, "agent-dispatch", "legacy", pin_root=True,
    )
    assert env_dispatch_with_stale["AGENT_DISPATCH_PAYLOAD_ROOT"] == str(launcher_payload)

    # 5. Active current-version snapshot wins over installed-plugins and stale payload-dir when launcher unset.
    active_snap = home / ".agent-index" / "snapshots" / "0.9.0-dev1"
    stale_index_snap = home / ".agent-index" / "snapshots" / "0.1.0-dev100"
    write(active_snap / "plugin.json", '{"name":"agent-index"}\n')
    write(stale_index_snap / "snapshot-provenance.json", "{}\n")
    write(home / ".agent-index" / "current-version", "0.9.0-dev1\n")
    write(home / ".agent-index" / "payload-dir", f"{stale_index_snap}\n")
    installed_index = home / ".copilot" / "installed-plugins" / "copilot-extensions" / "agent-index"
    write(installed_index / "plugin.json", '{"name":"agent-index"}\n')
    env_index = services.side_environment(
        services.scrubbed_environment({}), home, "agent-index", "legacy", pin_root=True,
    )
    assert env_index["AGENT_INDEX_PAYLOAD_ROOT"] == str(active_snap)

    # 6. installed-plugins wins over stale payload-dir when neither launcher nor current-version snapshot exists.
    stale_bridge_snap = home / ".agent-bridge" / "snapshots" / "0.1.0-dev100"
    write(stale_bridge_snap / "snapshot-provenance.json", "{}\n")
    write(home / ".agent-bridge" / "payload-dir", f"{stale_bridge_snap}\n")
    env_bridge_with_stale = services.side_environment(
        services.scrubbed_environment({}), home, "agent-bridge", "legacy", pin_root=True,
    )
    assert env_bridge_with_stale["AGENT_BRIDGE_PAYLOAD_ROOT"] == str(installed_payload)

    # 7. payload-dir is used only as last fallback when launcher, current-version snapshot, and installed-plugins are absent.
    fallback_payload = home / ".agent-logger" / "snapshots" / "0.2.0"
    write(fallback_payload / "snapshot-provenance.json", "{}\n")
    write(home / ".agent-logger" / "payload-dir", f"{fallback_payload}\n")
    env_logger = services.side_environment(
        services.scrubbed_environment({}), home, "agent-logger", "legacy", pin_root=True,
    )
    assert env_logger["AGENT_LOGGER_PAYLOAD_ROOT"] == str(fallback_payload)


def test_e26_installed_gaps_ignores_stale_payload_dir_when_live_source_is_current(
    home: Path,
) -> None:
    """E26: stale ~/.<app>/payload-dir pointing to an ancient snapshot does not trigger false installed_gaps."""
    from worktree_manager import footprint_migration_lifecycle as lifecycle

    marked = lifecycle.ADMISSION_MARKER.decode("utf-8") + "\n"
    unmarked = "# ancient pre-admission resolver\n"

    # Case A: launcher PAYLOAD_ROOT is current (marked), payload-dir points to ancient unmarked snapshot.
    stale_dispatch = home / ".agent-dispatch" / "snapshots" / "0.1.2-dev205"
    current_dispatch = home / ".copilot" / "installed-plugins" / "copilot-extensions" / "agent-dispatch"
    write(stale_dispatch / "scripts" / "installation-context" / "_installation_context_maintenance.py", unmarked)
    write(current_dispatch / "scripts" / "installation-context" / "_installation_context_maintenance.py", marked)
    write(home / ".agent-dispatch" / "payload-dir", f"{stale_dispatch}\n")
    write(
        home / ".local" / "bin" / "agent-dispatch.ps1",
        f"$env:AGENT_DISPATCH_PAYLOAD_ROOT = '{current_dispatch}'\n",
    )

    # Case B: current-version snapshot is current (marked), payload-dir points to ancient unmarked snapshot.
    stale_vault = home / ".agent-vault" / "snapshots" / "0.1.0-dev100"
    current_vault = home / ".agent-vault" / "snapshots" / "0.4.2-dev1"
    write(stale_vault / "scripts" / "installation-context" / "_installation_context_maintenance.py", unmarked)
    write(current_vault / "scripts" / "installation-context" / "_installation_context_maintenance.py", marked)
    write(home / ".agent-vault" / "current-version", "0.4.2-dev1\n")
    write(home / ".agent-vault" / "payload-dir", f"{stale_vault}\n")

    # Case C: installed-plugins is current (marked), payload-dir points to ancient unmarked snapshot.
    stale_aw = home / ".agent-worktrees" / "snapshots" / "1.5.5-dev60"
    current_aw = home / ".copilot" / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    write(current_aw / "plugin.json", '{"name":"agent-worktrees"}\n')
    write(stale_aw / "scripts" / "installation-context" / "_installation_context_maintenance.py", unmarked)
    write(current_aw / "scripts" / "installation-context" / "_installation_context_maintenance.py", marked)
    write(home / ".agent-worktrees" / "payload-dir", f"{stale_aw}\n")

    assert lifecycle.installed_gaps(home, ("agent-dispatch", "agent-vault", "agent-worktrees")) == {}

    # Case D: provenance-backed snapshot confirmed by current-version takes precedence over a
    # global launcher naming a different publisher whose resolver lacks maintenance admission.
    confirmed_snap = home / ".agent-mcp" / "snapshots" / "0.8.0-dev1"
    other_publisher = home / "other-publisher" / "agent-mcp"
    write(confirmed_snap / "snapshot-provenance.json", "{}\n")
    write(confirmed_snap / "scripts" / "installation-context" / "_installation_context_maintenance.py", marked)
    write(other_publisher / "plugin.json", '{"name":"agent-mcp"}\n')
    write(other_publisher / "scripts" / "installation-context" / "_installation_context_maintenance.py", unmarked)
    write(home / ".agent-mcp" / "current-version", "0.8.0-dev1\n")
    write(home / ".agent-mcp" / "payload-dir", f"{confirmed_snap}\n")
    write(
        home / ".local" / "bin" / "agent-mcp.ps1",
        f"$env:AGENT_MCP_PAYLOAD_ROOT = '{other_publisher}'\n",
    )
    assert services.resolve_payload_root(home, "agent-mcp", "legacy") == confirmed_snap
    assert lifecycle.installed_gaps(home, ("agent-mcp",)) == {}

    # If the actual live payload lacks the admission marker, installed_gaps still flags it!
    write(current_dispatch / "scripts" / "installation-context" / "_installation_context_maintenance.py", unmarked)
    gaps = lifecycle.installed_gaps(home, ("agent-dispatch", "agent-vault", "agent-worktrees"))
    assert list(gaps) == ["agent-dispatch"]
    assert str(current_dispatch) in gaps["agent-dispatch"][0]

    # Actual gate selection: when legacy bin/runtime-gate.* coexists with a stale payload-dir
    # containing snapshot-provenance.json, side_launcher selects <live_payload>/scripts/runtime-gate.*
    # so the invoked gate uses the live payload (never the stale payload-dir snapshot), and
    # installed_gaps checks only the selected payload gate's helper tree (not unused bin/ helpers).
    gate_name = "runtime-gate.ps1" if os.name == "nt" else "runtime-gate.sh"
    write(stale_dispatch / "snapshot-provenance.json", "{}\n")
    write(home / ".agent-dispatch" / "bin" / gate_name, "# legacy bin gate\n")
    write(
        home / ".agent-dispatch" / "bin" / "installation-context" / "_installation_context_maintenance.py",
        unmarked,
    )
    write(
        current_dispatch / "scripts" / "installation-context" / "_installation_context_maintenance.py",
        marked,
    )
    live_gate = write(current_dispatch / "scripts" / gate_name, "# live payload gate\n")
    selected_gate, pin = services.side_launcher(home, "agent-dispatch", "legacy")
    assert selected_gate == live_gate and pin is True
    assert lifecycle.installed_gaps(home, ("agent-dispatch",)) == {}
    env = services.side_environment(
        services.scrubbed_environment({}), home, "agent-dispatch", "legacy", pin_root=pin,
    )
    assert env["AGENT_DISPATCH_PAYLOAD_ROOT"] == str(current_dispatch)
    assert env["AGENT_DISPATCH_INSTALL_DIR"] == str(home / ".agent-dispatch")
    if os.name == "nt":
        # Execute the real agent-dispatch runtime-gate.ps1 from <live_payload>/scripts/ and
        # confirm it rejects stale payload-dir and binds strictly to AGENT_DISPATCH_PAYLOAD_ROOT.
        import shutil

        real_gate = (
            Path(__file__).resolve().parents[2]
            / "plugins" / "agent-dispatch" / "scripts" / "runtime-gate.ps1"
        )
        if real_gate.is_file():
            shutil.copyfile(real_gate, live_gate)
            pwsh = shutil.which("pwsh") or shutil.which("powershell.exe")
            assert pwsh is not None
            # Put a marker-lacking resolver ONLY in stale_dispatch and a valid marker ONLY in current_dispatch.
            write(stale_dispatch / "scripts" / "resolve-runtime.ps1", "# ancient stale resolver\n")
            write(
                current_dispatch / "scripts" / "resolve-runtime.ps1",
                "# Trace contract: normal/read-only/ready-v1\n",
            )
            write(
                current_dispatch / "scripts" / "installation-context" / "installation-context.ps1",
                'Write-Output \'{"status":"blocked","reason":"live-payload-gate-reached"}\'\nexit 0\n',
            )
            completed = subprocess.run(
                [pwsh, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(live_gate), "_stop-coordinator"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                env={**os.environ, **env}, timeout=30, check=False,
            )
            assert "live-payload-gate-reached" in (completed.stdout + completed.stderr), (
                completed.stdout + completed.stderr
            )
    else:
        import shutil

        real_gate = (
            Path(__file__).resolve().parents[2]
            / "plugins" / "agent-dispatch" / "scripts" / "runtime-gate.sh"
        )
        bash = shutil.which("bash")
        if real_gate.is_file() and bash is not None:
            shutil.copyfile(real_gate, live_gate)
            write(stale_dispatch / "scripts" / "resolve-runtime.sh", "# ancient stale resolver\n")
            write(
                current_dispatch / "scripts" / "resolve-runtime.sh",
                "# Trace contract: normal/read-only/ready-v1\n",
            )
            write(
                current_dispatch / "scripts" / "installation-context" / "json-query.awk",
                'BEGIN { print "live-payload-gate-reached" }\n',
            )
            helper = write(
                current_dispatch / "scripts" / "installation-context" / "installation-context.sh",
                "#!/bin/sh\necho 'live-payload-gate-reached' >&2\nexit 1\n",
            )
            helper.chmod(0o755)
            completed = subprocess.run(
                [bash, str(live_gate), "_stop-coordinator"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                env={**os.environ, **env}, timeout=30, check=False,
            )
            assert "live-payload-gate-reached" in (completed.stdout + completed.stderr), (
                completed.stdout + completed.stderr
            )


def test_e13_dispatch_runtime_gate_ps1_handles_empty_payload_root(tmp_path: Path) -> None:
    """E13: invoking legacy bin/runtime-gate.ps1 with empty PAYLOAD_ROOT does not crash Join-Path."""
    import shutil

    pwsh = shutil.which("pwsh") or (shutil.which("powershell") if os.name == "nt" else None)
    if not pwsh:
        pytest.skip("PowerShell not available")

    repo_root = Path(__file__).resolve().parents[2]
    real_gate = repo_root / "plugins" / "agent-dispatch" / "scripts" / "runtime-gate.ps1"
    assert real_gate.is_file()

    legacy_root = tmp_path / ".agent-dispatch"
    bin_dir = legacy_root / "bin"
    bin_dir.mkdir(parents=True)
    gate = bin_dir / "runtime-gate.ps1"
    shutil.copy2(real_gate, gate)

    write(
        bin_dir / "installation-context" / "installation-context.ps1",
        f"""param([string]$Action, [string]$PayloadRoot, [string]$PluginId, [string]$LegacyRoot)
@{{
    status = 'ready'
    actualMode = 'legacy'
    desiredMode = 'legacy'
    installGeneration = 'g1'
    legacy = @{{ root = '{legacy_root}' }}
}} | ConvertTo-Json -Compress
exit 0
""",
    )
    write(
        bin_dir / "resolve-runtime.ps1",
        f"# Trace contract: normal/read-only/ready-v1\n$AgentRtPy = '{sys.executable}'\n",
    )
    write(
        bin_dir / "_bootstrap_python" / "bootstrap-uv.ps1",
        """function Get-UvRuntimeAdmissionBudget {
    return [pscustomobject]@{ TimeoutMilliseconds = 30000; CleanupMilliseconds = 1000 }
}
function Resolve-UvRuntimePython {
    param([string]$ExpectedPython, [scriptblock]$InvokeCaptured)
    return [pscustomobject]@{ Status = 'selected'; Python = $ExpectedPython }
}
""",
    )
    write(bin_dir / "_bootstrap_python" / "bootstrap-capture.ps1", "# stub\n")
    write(bin_dir / "_bootstrap_python" / "versioned_runtime_native.ps1", "# stub\n")

    env = {
        k: v for k, v in os.environ.items()
        if not k.upper().startswith("AGENT_DISPATCH_")
        and k.upper() != "COPILOT_EXTENSIONS_CONTEXT"
    }
    env["USERPROFILE"] = str(tmp_path)
    env["HOME"] = str(tmp_path)
    completed = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(gate), "--help"],
        env=env, capture_output=True, text=True, timeout=30, check=False,
    )
    combined = (completed.stdout or "") + "\n" + (completed.stderr or "")
    assert "Cannot bind argument to parameter 'Path' because it is an empty string" not in combined, combined
    assert "command evidence support unavailable; original command continues." in combined, combined


def test_e14_census_excludes_read_only_footprint_migrate_status_and_plan(home: Path) -> None:
    """E14: footprint migrate --status and --plan are excluded as migration-observer, never holders."""
    from worktree_manager import footprint_migration_processes as processes

    root = home / ".copilot-extensions" / "apps" / "worktree-manager"
    slot = root / "versions" / "0.10.1-dev1"
    launcher_py = slot / ".runtime-bootstrap" / "runtime_launcher.py"

    status_poller = ProcessInfo(
        pid=5001, parent=1,
        exe=r"C:\Python311\python.exe",
        cmdline=f'python.exe "{launcher_py}" -m worktree_manager footprint migrate --status',
    )
    plan_reader = ProcessInfo(
        pid=5002, parent=1,
        exe=r"C:\Python311\python.exe",
        cmdline=f'python.exe "{launcher_py}" -m worktree_manager footprint migrate --plan --json',
    )
    pwsh_status = ProcessInfo(
        pid=5003, parent=1,
        exe=r"C:\Program Files\PowerShell\7\pwsh.exe",
        cmdline=f'pwsh.exe -NoProfile -File "{slot / "worktree-manager.ps1"}" footprint migrate --status',
    )
    mutating_apply = ProcessInfo(
        pid=5004, parent=1,
        exe=r"C:\Python311\python.exe",
        cmdline=f'python.exe "{launcher_py}" -m worktree_manager footprint migrate --apply',
    )
    wrapped_status = ProcessInfo(
        pid=5005, parent=1,
        exe=r"C:\Python311\python.exe",
        cmdline=f'python.exe "{launcher_py}" -m agent_worktrees run -- worktree-manager footprint migrate --status',
    )
    bundled_bash_inline = ProcessInfo(
        pid=5006, parent=1,
        exe="/bin/bash",
        cmdline=(
            f"bash -lc '{slot / 'worktree-manager.sh'} footprint migrate --status; "
            f"python {root}/writer.py'"
        ),
    )
    spaced_root = home / "spaced dir" / ".copilot-extensions" / "apps" / "worktree-manager"
    spaced_launcher = spaced_root / "versions" / "0.10.1-dev1" / ".runtime-bootstrap" / "runtime_launcher.py"
    linux_raw = b"\0".join([
        b"/usr/bin/python3",
        str(spaced_launcher).encode("utf-8"),
        b"-m", b"worktree_manager", b"footprint", b"migrate", b"--status",
    ]) + b"\0"
    linux_cmdline, linux_argv = processes.linux_command(linux_raw)
    linux_spaced_status = ProcessInfo(
        pid=5007, parent=1,
        exe="/usr/bin/python3",
        cmdline=linux_cmdline,
        argv=linux_argv,
    )
    bash_errexit_plan = ProcessInfo(
        pid=5008, parent=1,
        exe="/bin/bash",
        cmdline=f"bash -e {slot / 'worktree-manager.sh'} footprint migrate --plan",
    )

    result = processes.census(
        [root, spaced_root],
        enumerator=lambda: [
            status_poller, plan_reader, pwsh_status,
            mutating_apply, wrapped_status, bundled_bash_inline,
            linux_spaced_status, bash_errexit_plan,
        ],
        self_pid=9999,
    )
    excluded_reasons = {proc.pid: reason for reason, proc in result.excluded}
    holder_pids = {proc.pid for proc in result.holders}
    assert excluded_reasons[5001] == "migration-observer"
    assert excluded_reasons[5002] == "migration-observer"
    assert excluded_reasons[5003] == "migration-observer"
    assert excluded_reasons[5007] == "migration-observer"
    assert excluded_reasons[5008] == "migration-observer"
    assert 5004 in holder_pids
    assert 5005 in holder_pids
    assert 5006 in holder_pids


def test_e16_census_excludes_uv_run_wrapper_for_footprint_migrate(home: Path) -> None:
    """E16: uv.exe run --no-sync ... worktree-manager.py footprint migrate is excluded safely."""
    from worktree_manager import footprint_migration_processes as processes

    root = home / ".copilot-extensions" / "apps" / "worktree-manager"
    slot = root / "versions" / "0.11.3-dev1+abc123"
    uv_exe = home / ".local" / "bin" / "uv.exe"
    script = slot / "worktree-manager.py"
    base_uv = (
        f'"{uv_exe}" run --locked --no-dev --no-editable --link-mode hardlink '
        f"--python cpython-3.11.18-windows-x86_64-none --managed-python --no-sync "
        f'--no-python-downloads --project "{slot}" '
    )

    uv_ancestor_plan = ProcessInfo(
        pid=6001, parent=1, exe=str(uv_exe),
        cmdline=f'{base_uv}python -I -X utf8 -B "{script}" footprint migrate --plan',
    )
    self_python_plan = ProcessInfo(
        pid=6002, parent=6001, exe=r"C:\Python311\python.exe",
        cmdline=f'python.exe -I -X utf8 -B "{script}" footprint migrate --plan',
    )
    uv_sibling_status = ProcessInfo(
        pid=6003, parent=1, exe=str(uv_exe),
        cmdline=f'{base_uv}python -I -X utf8 -B "{script}" footprint migrate --status',
    )
    uv_inline_c = ProcessInfo(
        pid=6004, parent=1, exe=str(uv_exe),
        cmdline=f'{base_uv}python -c "import worktree_manager; # footprint migrate --plan"',
    )
    uv_bundled_ic = ProcessInfo(
        pid=6005, parent=1, exe=str(uv_exe),
        cmdline=f'{base_uv}python -Ic "import worktree_manager; # footprint migrate --plan"',
    )
    uv_without_no_sync = ProcessInfo(
        pid=6006, parent=1, exe=str(uv_exe),
        cmdline=f'"{uv_exe}" run --project "{slot}" python -I "{script}" footprint migrate --plan',
    )
    uv_with_extra_pkg = ProcessInfo(
        pid=6007, parent=1, exe=str(uv_exe),
        cmdline=f'{base_uv}--with rogue-pkg python -I "{script}" footprint migrate --plan',
    )
    uv_sibling_apply = ProcessInfo(
        pid=6008, parent=1, exe=str(uv_exe),
        cmdline=f'{base_uv}python -I -X utf8 -B "{script}" footprint migrate --apply',
    )

    result = processes.census(
        [root],
        enumerator=lambda: [
            uv_ancestor_plan, self_python_plan, uv_sibling_status,
            uv_inline_c, uv_bundled_ic, uv_without_no_sync,
            uv_with_extra_pkg, uv_sibling_apply,
        ],
        self_pid=6002,
    )
    excluded_reasons = {proc.pid: reason for reason, proc in result.excluded}
    holder_pids = {proc.pid for proc in result.holders}
    assert result.hosting == ()
    assert excluded_reasons[6001] == "migration-launcher"
    assert excluded_reasons[6002] == "migration"
    assert excluded_reasons[6003] == "migration-observer"
    assert holder_pids == {6004, 6005, 6006, 6007, 6008}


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


def test_e20_apply_writes_suite_footprint_receipt_for_registered_suite_and_rollback_cleans_it(
    home: Path, tmp_path: Path,
) -> None:
    """E20: legacy->new writes registry/footprint.json usable by registered_suite; rollback removes it."""
    import json
    from worktree_manager import harness_state, registered_suite

    dispatch_profile(home)
    srcroot = tmp_path / "src"
    harness_anchor = srcroot / "sample-harness"
    knowledge_anchor = srcroot / "dotfiles"
    harness_anchor.mkdir(parents=True)
    knowledge_anchor.mkdir(parents=True)
    platform_key = harness_state._platform_key()

    write(
        home / ".agent-worktrees" / "projects.yaml",
        "projects:\n  dotfiles: {}\n  sample-harness: {}\n",
    )
    write(
        home / ".agent-worktrees" / "repos.yaml",
        f"repos:\n"
        f"  dotfiles:\n    class: knowledge\n    {platform_key}: {json.dumps(str(knowledge_anchor))}\n"
        f"  sample-harness:\n    class: worktree\n    {platform_key}: {json.dumps(str(harness_anchor))}\n",
    )
    write(
        home / ".agent-worktrees" / "config.yaml",
        f"srcroot: {json.dumps(str(srcroot))}\n",
    )

    world = World(home)
    footprints = FakeFootprints(home, DISPATCH)
    steps = world.steps(footprints)
    applied = run(migration.apply, home, steps, enumerator=world.enumerate)
    assert applied["outcome"] == "applied", applied

    suite = states.suite_root(home)
    receipt_path = suite / "registry" / "footprint.json"
    assert receipt_path.is_file()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt == {
        "schema": "copilot-extensions.suite-footprint",
        "version": 1,
        "root": str(suite),
        "default_project": "sample-harness",
        "srcroot": str(srcroot),
    }

    # registered_suite.registrations(suite) (called by bootstrap.ps1 / onboard.py) succeeds.
    default, anchors = registered_suite.registrations(suite)
    assert default == "sample-harness"
    assert anchors == {"dotfiles": knowledge_anchor, "sample-harness": harness_anchor}
    # Never reported as foreign state on the new side.
    assert states.foreign_state(home, states.build_map(home)) == []

    # Rollback removes the synthesized receipt and never copies footprint.json to legacy.
    rolled = run(migration.rollback, home, world.steps(footprints), enumerator=world.enumerate)
    assert rolled["outcome"] == "rolled-back", rolled
    assert not receipt_path.exists()
    assert not (home / ".agent-worktrees" / "footprint.json").exists()


def test_e20_receipt_edge_cases_repo_name_ambiguity_bare_anchor_edits_and_empty_registry(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E20 review edges: repo_name default, ambiguity, bare-anchor warning, post-apply edit, empty registry."""
    import json
    from worktree_manager import bootstrap_harness, footprint_migration_receipt as receipts, harness_state

    suite = states.suite_root(home)
    registry = suite / "registry"
    folder = states.migration_dir(home, "20261210T200000Z-e20edge1")
    platform_key = harness_state._platform_key()

    # 1. Multiple non-knowledge harnesses without an explicit default skip guessing instead of picking wrong.
    anchor_a = tmp_path / "src" / "alpha"
    anchor_b = tmp_path / "src" / "beta"
    anchor_a.mkdir(parents=True)
    anchor_b.mkdir(parents=True)
    write(registry / "projects.yaml", "projects:\n  alpha: {}\n  beta: {}\n")
    write(
        registry / "repos.yaml",
        f"repos:\n"
        f"  alpha:\n    {platform_key}: {json.dumps(str(anchor_a))}\n"
        f"  beta:\n    {platform_key}: {json.dumps(str(anchor_b))}\n",
    )
    journal: dict[str, object] = {"migrationId": "20261210T200000Z-e20edge1"}
    skipped = receipts.ensure_suite_footprint_receipt(
        home, suite, folder, journal, persist=lambda: None,
    )
    assert skipped is not None and skipped["reason"] == "ambiguous-default-project"
    assert not (registry / "footprint.json").exists()

    # 2. Legacy config.yaml repo_name selects the intended harness among multiple candidates.
    write(registry / "config.yaml", "repo_name: beta\n")
    persisted: list[str] = []
    written = receipts.ensure_suite_footprint_receipt(
        home, suite, folder, journal,
        persist=lambda: persisted.append(str(journal.get("suiteFootprintReceipt"))),
    )
    assert written is not None and written["defaultProject"] == "beta"
    assert persisted and "'state': 'pending'" in persisted[0]

    # 3. Post-apply edits to footprint.json are preserved on rollback rather than overwritten or deleted.
    receipt_path = registry / "footprint.json"
    edited = json.loads(receipt_path.read_text(encoding="utf-8"))
    edited["default_project"] = "alpha"
    receipt_path.write_text(json.dumps(edited) + "\n", encoding="utf-8")
    preserved = receipts.restore_suite_footprint_receipt(home, suite, folder, journal)
    assert preserved is not None and preserved.get("preservedEdited") is True
    assert json.loads(receipt_path.read_text(encoding="utf-8"))["default_project"] == "alpha"
    receipt_path.unlink()

    # 4. Bare Git anchor records compatibilityWarning without mutating the registered anchor.
    bare_anchor = tmp_path / "src" / "bare-repo.git"
    (bare_anchor / "objects").mkdir(parents=True)
    (bare_anchor / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    write(registry / "projects.yaml", "projects:\n  bare-repo: {}\n")
    write(
        registry / "repos.yaml",
        f"repos:\n  bare-repo:\n    {platform_key}: {json.dumps(str(bare_anchor))}\n",
    )
    bare_journal: dict[str, object] = {"migrationId": "20261210T200001Z-e20bare1"}
    bare_rec = receipts.ensure_suite_footprint_receipt(
        home, suite, states.migration_dir(home, "20261210T200001Z-e20bare1"),
        bare_journal, persist=lambda: None,
    )
    assert bare_rec is not None and "materialized worktree" in str(bare_rec.get("compatibilityWarning", ""))

    # 5. Migrated config-only registry (no registered projects yet, or empty projects: {})
    #    preserves copied config.yaml and existing repos.yaml entries on first_registration,
    #    and recovers cleanly if publication is interrupted after repos.yaml.
    empty_suite = tmp_path / "empty-suite"
    empty_reg = empty_suite / "registry"
    write(empty_reg / "config.yaml", "machine: migrated-box\n")
    write(empty_reg / "projects.yaml", "projects: {}\n")
    write(
        empty_reg / "repos.yaml",
        "account_map:\n  example-org: example-acct\nrepos:\n  companion:\n    class: knowledge\n",
    )
    from worktree_manager.git_routing import checkout_environment

    git_env = checkout_environment(os.environ)
    checkout = tmp_path / "src" / "new-harness"
    checkout.mkdir(parents=True)
    subprocess.run(["git", "init", "--quiet", str(checkout)], env=git_env, check=True)
    real_replace = os.replace
    replace_calls = [0]

    def fail_second_replace(src: object, dst: object) -> None:
        replace_calls[0] += 1
        if replace_calls[0] == 2:
            raise OSError("simulated interruption after repos.yaml")
        real_replace(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr("worktree_manager.footprint_migration_copy.os.replace", fail_second_replace)
    with pytest.raises(OSError, match="simulated interruption"):
        bootstrap_harness.first_registration(empty_suite, tmp_path / "src", str(checkout))
    assert not (empty_reg / "footprint.json").exists()
    monkeypatch.setattr("worktree_manager.footprint_migration_copy.os.replace", real_replace)
    registered = bootstrap_harness.first_registration(empty_suite, tmp_path / "src", str(checkout))
    assert registered.samefile(checkout)
    assert (empty_reg / "config.yaml").read_text(encoding="utf-8") == "machine: migrated-box\n"
    repos_after = json.loads((empty_reg / "repos.yaml").read_text(encoding="utf-8"))
    assert repos_after["account_map"] == {"example-org": "example-acct"}
    assert "companion" in repos_after["repos"]
    assert (empty_reg / "footprint.json").is_file()

    # 5b. Legacy projects.yaml-only registry (no repos.yaml) works in registrations(),
    #     refresh_registrations(), and harness_onboarding.register_companion().
    from worktree_manager import harness_onboarding, registered_suite

    proj_only_suite = tmp_path / "proj-only-suite"
    proj_only_reg = proj_only_suite / "registry"
    write(proj_only_reg / "projects.yaml", f"projects:\n  new-harness:\n    anchor: {json.dumps(str(checkout))}\n")
    write(
        proj_only_reg / "footprint.json",
        json.dumps({
            "schema": "copilot-extensions.suite-footprint", "version": 1,
            "root": str(proj_only_suite), "default_project": "new-harness", "srcroot": str(tmp_path / "src"),
        }) + "\n",
    )
    default_only, anchors_only = registered_suite.registrations(proj_only_suite)
    assert default_only == "new-harness" and anchors_only["new-harness"] == checkout
    assert bootstrap_harness.refresh_registrations(proj_only_suite, tmp_path / "src", None) == checkout
    companion_dir = tmp_path / "src" / "dotfiles"
    companion_dir.mkdir(parents=True)
    harness_onboarding.register_companion(
        proj_only_suite, "dotfiles", "https://github.com/example/dotfiles", companion_dir,
    )
    assert "dotfiles" in json.loads((proj_only_reg / "repos.yaml").read_text(encoding="utf-8"))["repos"]

    # 5c. Contended empty repos.lock times out cleanly without writing a sentinel byte.
    lock_file = empty_reg / "repos.lock"
    lock_file.write_bytes(b"")
    with bootstrap_harness._sidecar_lock(lock_file, timeout=0.2):
        assert lock_file.stat().st_size == 0
        with pytest.raises(TimeoutError):
            with bootstrap_harness._sidecar_lock(lock_file, timeout=0.05):
                pass

    # 6. Ambiguous multi-harness registry without footprint.json accepts an explicit --repo choice.
    ambig_suite = tmp_path / "ambig-suite"
    ambig_reg = ambig_suite / "registry"
    subprocess.run(["git", "init", "--quiet", str(anchor_a)], env=git_env, check=True)
    subprocess.run(["git", "init", "--quiet", str(anchor_b)], env=git_env, check=True)
    write(ambig_reg / "projects.yaml", "projects:\n  alpha: {}\n  beta: {}\n")
    write(
        ambig_reg / "repos.yaml",
        f"repos:\n"
        f"  alpha:\n    {platform_key}: {json.dumps(str(anchor_a))}\n"
        f"  beta:\n    {platform_key}: {json.dumps(str(anchor_b))}\n",
    )
    chosen = bootstrap_harness.first_registration(ambig_suite, tmp_path / "src", str(anchor_b))
    assert chosen.samefile(anchor_b)
    assert json.loads((ambig_reg / "footprint.json").read_text(encoding="utf-8"))["default_project"] == "beta"

    # 7. Retry after a crashed pending record preserves a recovery-created receipt with a different digest.
    retry_home = tmp_path / "retry-home"
    retry_suite = states.suite_root(retry_home)
    retry_reg = retry_suite / "registry"
    write(retry_reg / "projects.yaml", "projects:\n  alpha: {}\n")
    write(retry_reg / "repos.yaml", f"repos:\n  alpha:\n    {platform_key}: {json.dumps(str(anchor_a))}\n")
    recovery_receipt = {
        "schema": "copilot-extensions.suite-footprint", "version": 1,
        "root": str(retry_suite), "default_project": "alpha", "srcroot": str(tmp_path / "custom-src"),
    }
    write(retry_reg / "footprint.json", json.dumps(recovery_receipt) + "\n")
    crashed_prior = {
        "migrationId": "20261210T200002Z-crash001", "direction": "legacy-to-new", "state": "copying",
        "suiteFootprintReceipt": {"state": "pending", "created": True, "sha256After": "0" * 64},
    }
    retry_journal: dict[str, object] = {"migrationId": "20261210T200003Z-retry001"}
    res = receipts.ensure_suite_footprint_receipt(
        retry_home, retry_suite, states.migration_dir(retry_home, "20261210T200003Z-retry001"),
        retry_journal, persist=lambda: None,
        prior_journals=[crashed_prior], folder_for=lambda mid: states.migration_dir(retry_home, mid),
    )
    assert res is not None and res.get("preserved") is True
    assert json.loads((retry_reg / "footprint.json").read_text(encoding="utf-8"))["srcroot"] == str(tmp_path / "custom-src")

    # 7b. Recovery-created receipt naming a project absent from legacy projects.yaml is still preserved
    #     untouched on retry, with the registry conflict reported via compatibilityWarning.
    conflict_receipt = {
        "schema": "copilot-extensions.suite-footprint", "version": 1,
        "root": str(retry_suite), "default_project": "gamma", "srcroot": str(tmp_path / "custom-src"),
    }
    write(retry_reg / "footprint.json", json.dumps(conflict_receipt) + "\n")
    conflict_journal: dict[str, object] = {"migrationId": "20261210T200004Z-retry002"}
    conflict_folder = states.migration_dir(retry_home, "20261210T200004Z-retry002")
    conflict_res = receipts.ensure_suite_footprint_receipt(
        retry_home, retry_suite, conflict_folder, conflict_journal, persist=lambda: None,
        prior_journals=[crashed_prior], folder_for=lambda mid: states.migration_dir(retry_home, mid),
    )
    assert conflict_res is not None and conflict_res.get("preserved") is True
    assert conflict_res.get("preservedEdited") is True and conflict_res.get("compatibilityWarning")
    assert json.loads((retry_reg / "footprint.json").read_text(encoding="utf-8"))["default_project"] == "gamma"
    assert not (conflict_folder / "displaced").exists()

    # 7c. Malformed recovery receipt (JSON array or missing default_project) raises ValueError in
    #     registered_suite.registrations() so apply records compatibilityWarning instead of aborting.
    write(retry_reg / "footprint.json", "[]\n")
    with pytest.raises(ValueError, match="JSON object"):
        registered_suite.registrations(retry_suite)
    write(
        retry_reg / "footprint.json",
        json.dumps({"schema": "copilot-extensions.suite-footprint", "version": 1, "root": str(retry_suite)}) + "\n",
    )
    with pytest.raises(ValueError, match="Default harness"):
        registered_suite.registrations(retry_suite)

    # 7d. Crash after persist() but before move_aside() is an unstarted displacement, not an edit:
    #     retry displaces the original incompatible receipt and writes the valid receipt.
    displace_home = tmp_path / "displace-home"
    displace_suite = states.suite_root(displace_home)
    displace_reg = displace_suite / "registry"
    write(displace_reg / "projects.yaml", "projects:\n  alpha: {}\n")
    write(displace_reg / "repos.yaml", f"repos:\n  alpha:\n    {platform_key}: {json.dumps(str(anchor_a))}\n")
    write(displace_reg / "footprint.json", json.dumps({"schema": "wrong", "version": 0}) + "\n")
    from worktree_manager import footprint_migration_copy as copy_mod

    crash_mid = "20261210T200005Z-crash002"
    crash_journal: dict[str, object] = {"migrationId": crash_mid, "direction": "legacy-to-new", "state": "copying"}
    real_move_aside = copy_mod.move_aside
    monkeypatch.setattr(receipts, "move_aside", lambda *_a, **_k: (_ for _ in ()).throw(OSError("crash before move")))
    with pytest.raises(OSError, match="crash before move"):
        receipts.ensure_suite_footprint_receipt(
            displace_home, displace_suite, states.migration_dir(displace_home, crash_mid),
            crash_journal, persist=lambda: None,
        )
    monkeypatch.setattr(receipts, "move_aside", real_move_aside)
    retry_mid2 = "20261210T200006Z-retry003"
    retry_j2: dict[str, object] = {"migrationId": retry_mid2, "direction": "legacy-to-new"}
    rec_after_crash = receipts.ensure_suite_footprint_receipt(
        displace_home, displace_suite, states.migration_dir(displace_home, retry_mid2),
        retry_j2, persist=lambda: None,
        prior_journals=[crash_journal], folder_for=lambda mid: states.migration_dir(displace_home, mid),
    )
    assert rec_after_crash is not None and rec_after_crash["state"] == "written"
    assert json.loads((displace_reg / "footprint.json").read_text(encoding="utf-8"))["default_project"] == "alpha"

    # 7e. Edited receipt preserved during rollback is carried via preservedReceiptSha256 across the
    #     successful rollback so the next apply warns instead of overwriting it.
    rb_home = tmp_path / "rb-preserve-home"
    rb_suite = states.suite_root(rb_home)
    rb_reg = rb_suite / "registry"
    write(rb_reg / "projects.yaml", "projects:\n  alpha: {}\n")
    write(rb_reg / "repos.yaml", f"repos:\n  alpha:\n    {platform_key}: {json.dumps(str(anchor_a))}\n")
    ap1 = "20261210T200007Z-apply010"
    ap1_j: dict[str, object] = {"migrationId": ap1, "direction": "legacy-to-new", "state": "applied"}
    receipts.ensure_suite_footprint_receipt(
        rb_home, rb_suite, states.migration_dir(rb_home, ap1), ap1_j, persist=lambda: None,
    )
    edited_doc = {
        "schema": "copilot-extensions.suite-footprint", "version": 1,
        "root": str(rb_suite), "default_project": "operator-edit", "srcroot": str(tmp_path / "src"),
    }
    write(rb_reg / "footprint.json", json.dumps(edited_doc) + "\n")
    rb_j: dict[str, object] = {
        "migrationId": "20261210T200008Z-rollb010", "direction": "new-to-legacy",
        "state": "rolled-back", "revertsMigrationId": ap1,
    }
    states.restore_receipt_for(rb_home, ap1_j, rb_j)
    assert rb_j.get("preservedReceiptOperatorOwned") is True
    assert isinstance(rb_j.get("preservedReceiptSha256"), str)
    # Operator edits the operator-owned receipt a second time while legacy is selected.
    second_edit = {
        "schema": "copilot-extensions.suite-footprint", "version": 1,
        "root": str(rb_suite), "default_project": "operator-second-edit", "srcroot": str(tmp_path / "src"),
    }
    write(rb_reg / "footprint.json", json.dumps(second_edit) + "\n")
    ap2 = "20261210T200009Z-apply011"
    ap2_j: dict[str, object] = {"migrationId": ap2, "direction": "legacy-to-new"}
    ap2_rec = receipts.ensure_suite_footprint_receipt(
        rb_home, rb_suite, states.migration_dir(rb_home, ap2), ap2_j, persist=lambda: None,
        prior_journals=[ap1_j, rb_j], folder_for=lambda mid: states.migration_dir(rb_home, mid),
    )
    assert ap2_rec is not None and ap2_rec.get("preserved") is True and ap2_rec.get("preservedEdited") is True
    assert ap2_rec.get("compatibilityWarning")
    assert json.loads((rb_reg / "footprint.json").read_text(encoding="utf-8"))["default_project"] == "operator-second-edit"

    # 7f. Unreadable existing receipt with unresolved prior cleanup is kept in place with warning.
    unread_j: dict[str, object] = {"migrationId": "20261210T200010Z-apply012", "direction": "legacy-to-new"}
    real_sha256 = copy_mod.sha256
    monkeypatch.setattr(receipts, "sha256", lambda _p: (_ for _ in ()).throw(PermissionError("unreadable")))
    unread_rec = receipts.ensure_suite_footprint_receipt(
        rb_home, rb_suite, states.migration_dir(rb_home, "20261210T200010Z-apply012"),
        unread_j, persist=lambda: None,
        prior_journals=[ap1_j, {**rb_j, "suiteFootprintReceiptError": "PermissionError: locked"}],
        folder_for=lambda mid: states.migration_dir(rb_home, mid),
    )
    monkeypatch.setattr(receipts, "sha256", real_sha256)
    assert unread_rec is not None and unread_rec["state"] == "carried"
    assert "could not be verified" in str(unread_rec.get("compatibilityWarning", ""))
    assert json.loads((rb_reg / "footprint.json").read_text(encoding="utf-8"))["default_project"] == "operator-second-edit"

    # 7g. Empty projects.yaml with fallback-platform catalog entry detects checkout conflict.
    fb_suite = tmp_path / "fallback-conflict-suite"
    fb_reg = fb_suite / "registry"
    write(fb_reg / "projects.yaml", "projects: {}\n")
    fb_other = "wsl" if platform_key != "wsl" else "linux"
    write(fb_reg / "repos.yaml", f"repos:\n  new-harness:\n    {fb_other}: {json.dumps(str(anchor_a))}\n")
    with pytest.raises(ValueError, match="refers to another checkout"):
        bootstrap_harness.first_registration(fb_suite, tmp_path / "src", str(checkout))

    # 7h. Non-regular existing receipt (directory/FIFO) is rejected without touching it on apply or rollback.
    nonreg_home = tmp_path / "nonreg-home"
    nonreg_suite = states.suite_root(nonreg_home)
    (nonreg_suite / "registry" / "footprint.json").mkdir(parents=True)
    with pytest.raises(RuntimeError, match="not a regular file"):
        receipts.ensure_suite_footprint_receipt(
            nonreg_home, nonreg_suite, states.migration_dir(nonreg_home, "20261210T200011Z-nonreg1"),
            {"migrationId": "20261210T200011Z-nonreg1"}, persist=lambda: None,
        )
    nonreg_rb: dict[str, object] = {"migrationId": "20261210T200012Z-nonreg2"}
    states.restore_receipt_for(
        nonreg_home,
        {"migrationId": "20261210T200011Z-nonreg1", "suiteFootprintReceipt": {"state": "written", "created": True}},
        nonreg_rb,
    )
    assert "not a regular file" in str(nonreg_rb.get("suiteFootprintReceiptError", ""))
    assert (nonreg_suite / "registry" / "footprint.json").is_dir()

    # 8. Retrying local --repo whose basename differs from its custom registry key succeeds after receipt creation.
    alias_suite = tmp_path / "alias-suite"
    alias_reg = alias_suite / "registry"
    write(alias_reg / "projects.yaml", "projects:\n  custom-key: {}\n")
    write(alias_reg / "repos.yaml", f"repos:\n  custom-key:\n    {platform_key}: {json.dumps(str(anchor_b))}\n")
    first_alias = bootstrap_harness.first_registration(alias_suite, tmp_path / "src", str(anchor_b))
    assert first_alias.samefile(anchor_b)
    assert json.loads((alias_reg / "footprint.json").read_text(encoding="utf-8"))["default_project"] == "custom-key"
    second_alias = bootstrap_harness.first_registration(alias_suite, tmp_path / "src", str(anchor_b))
    assert second_alias.samefile(anchor_b)

    # 9. Repeated failed receipt cleanup carries originMigrationId + digest across apply/rollback instead of preserving.
    carry_home = tmp_path / "carry-home"
    carry_suite = states.suite_root(carry_home)
    carry_reg = carry_suite / "registry"
    write(carry_reg / "projects.yaml", "projects:\n  alpha: {}\n")
    write(carry_reg / "repos.yaml", f"repos:\n  alpha:\n    {platform_key}: {json.dumps(str(anchor_a))}\n")
    mid1 = "20261210T210001Z-apply001"
    j1: dict[str, object] = {"migrationId": mid1, "direction": "legacy-to-new", "state": "applied"}
    rec1 = receipts.ensure_suite_footprint_receipt(
        carry_home, carry_suite, states.migration_dir(carry_home, mid1), j1, persist=lambda: None,
    )
    assert rec1 is not None and rec1["state"] == "written"
    rb1: dict[str, object] = {
        "migrationId": "20261210T210002Z-rollb001", "direction": "new-to-legacy",
        "state": "rolled-back", "revertsMigrationId": mid1,
        "suiteFootprintReceiptError": "PermissionError: locked during rb1",
    }
    mid2 = "20261210T210003Z-apply002"
    j2: dict[str, object] = {"migrationId": mid2, "direction": "legacy-to-new", "state": "applied"}
    real_restore = receipts.restore_suite_footprint_receipt

    def fail_once(*_args: object, **_kwargs: object) -> object:
        raise PermissionError("still locked during apply #2")

    monkeypatch.setattr(receipts, "restore_suite_footprint_receipt", fail_once)
    rec2 = receipts.ensure_suite_footprint_receipt(
        carry_home, carry_suite, states.migration_dir(carry_home, mid2), j2, persist=lambda: None,
        prior_journals=[j1, rb1], folder_for=lambda mid: states.migration_dir(carry_home, mid),
    )
    monkeypatch.setattr(receipts, "restore_suite_footprint_receipt", real_restore)
    assert rec2 is not None and rec2["state"] == "carried" and rec2.get("preserved") is not True
    assert rec2["originMigrationId"] == mid1 and rec2["sha256After"] == rec1["sha256After"]
    assert j2.get("priorReceiptCleanupErrors")
    rb2: dict[str, object] = {"migrationId": "20261210T210004Z-rollb002", "direction": "new-to-legacy"}
    states.restore_receipt_for(carry_home, j2, rb2)
    assert "suiteFootprintReceiptError" not in rb2
    assert not (carry_reg / "footprint.json").exists()

    # 10. register_companion holds Worktrees' repos.lock and sentinel-aware pr-rewrite-authority.lock.
    lock_suite = tmp_path / "lock-suite"
    (lock_suite / "apps" / "agent-worktrees").mkdir(parents=True)
    (lock_suite / "registry").mkdir(parents=True)
    lock_companion = tmp_path / "src" / "lock-dotfiles"
    lock_companion.mkdir(parents=True)
    with bootstrap_harness._sidecar_lock(lock_suite / "registry" / "repos.lock", timeout=0.2):
        orig_pub = bootstrap_harness._registry_publication_lock
        monkeypatch.setattr(
            bootstrap_harness, "_registry_publication_lock",
            lambda r, reg, *, timeout=10.0: orig_pub(r, reg, timeout=0.05),
        )
        with pytest.raises(TimeoutError):
            harness_onboarding.register_companion(
                lock_suite, "lock-dotfiles", "https://github.com/example/lock-dotfiles", lock_companion,
            )
        monkeypatch.setattr(bootstrap_harness, "_registry_publication_lock", orig_pub)
    harness_onboarding.register_companion(
        lock_suite, "lock-dotfiles", "https://github.com/example/lock-dotfiles", lock_companion,
    )
    auth_lock = lock_suite / "apps" / "agent-worktrees" / "pr-rewrite-authority.lock"
    assert auth_lock.exists()
    if os.name == "nt":
        assert auth_lock.stat().st_size >= 1


def test_e28_agent_index_quiesce_switch_rollback_resume_and_preflight_gate(
    home: Path,
) -> None:
    """E28: running repo-opted-in agent-index stops/restarts cleanly across apply, rollback and resume."""
    import json

    from worktree_manager import footprint_migration_lifecycle as lifecycle

    dispatch_profile(home)
    write(home / ".agent-index" / "current-version", "0.12.16-dev1\n")
    install_launcher(home, "agent-index", "legacy agent-index\n")
    apps_plan = {
        **DISPATCH,
        "agent-index": ("0.12.17-dev1", ("agent-index",)),
    }

    # 1. Preflight flags an outdated legacy agent-index runtime-gate ONLY when agent-index is active,
    #    even when the legacy venv exposes versions/<current>/bin/agent-index (POSIX console script).
    gate_name = "runtime-gate.ps1" if os.name == "nt" else "runtime-gate.sh"
    console_script = write(
        home / ".agent-index" / "versions" / "0.12.16-dev1" / "bin" / _door_name("agent-index"),
        "#!/bin/sh\n# legacy venv console script\n",
    )
    # Without a runtime-gate at all, an ungated side-local console script is flagged when active.
    assert lifecycle.installed_gaps(home, ("agent-index",), active_apps=("agent-index",)) == {
        "agent-index": [str(console_script)],
    }
    payload = home / ".copilot" / "installed-plugins" / "copilot-extensions" / "agent-index"
    write(payload / "plugin.json", '{"name":"agent-index"}\n')
    write(
        payload / "scripts" / "installation-context" / "_installation_context_maintenance.py",
        lifecycle.ADMISSION_MARKER.decode("utf-8") + "\n",
    )
    unmarked_gate = write(payload / "scripts" / gate_name, "# legacy gate without index lifecycle admission\n")
    # Legacy side_launcher must prefer payload runtime-gate over versions/<current>/bin/agent-index.
    assert services.side_launcher(home, "agent-index", "legacy") == (unmarked_gate, True)
    assert lifecycle.installed_gaps(home, ("agent-index",)) == {}
    assert lifecycle.installed_gaps(home, ("agent-index",), active_apps=("agent-index",)) == {
        "agent-index": [str(unmarked_gate)],
    }

    # Once updated with the lifecycle admission marker, installed_gaps passes even when active.
    write(
        unmarked_gate,
        lifecycle.INDEX_LIFECYCLE_MARKER.decode("utf-8") + "\n",
    )
    assert services.side_launcher(home, "agent-index", "legacy") == (unmarked_gate, True)
    assert lifecycle.installed_gaps(home, ("agent-index",), active_apps=("agent-index",)) == {}

    # 2. Full legacy->new apply, new->legacy rollback, and failed-switch resume with a running
    #    passive agent-index daemon attributed via active.json.
    class IndexWorld(World):
        def start(self, app: str, side: str) -> None:
            if app != "agent-index":
                super().start(app, side)
                return
            self._next += 1
            pid = self._next
            root = self.root(app, side)
            write(root / "active.json", json.dumps({"active": {"pid": pid, "port": 41234}}) + "\n")
            cmdline = (
                f'"{self.python}" -I -B -X utf8 -m agent_index start '
                "--host 127.0.0.1 --port 41234 --passive"
            )
            self.running[app] = ProcessInfo(pid, None, self.python, cmdline)

        def runner(
            self, argv: Any, env: Any, timeout: float, log: Path,
        ) -> int:
            # Side-local runtime-gate invocation on legacy, or global launcher on new.
            if any(Path(str(arg)).name == gate_name for arg in argv):
                gate_idx = next(i for i, arg in enumerate(argv) if Path(str(arg)).name == gate_name)
                verb = tuple(argv[gate_idx + 1:])
                app = "agent-index"
                side = "legacy"
                self.verbs.append((app, verb, side))
                self.environments.append(dict(env))
                key = (app, " ".join(verb))
                if key in self.failures:
                    return self.failures[key]
                if verb == services.service(app).stop:
                    self.running.pop(app, None)
                elif verb == services.service(app).start:
                    self.start(app, side)
                return self.codes.get(key, 0)
            return super().runner(argv, env, timeout, log)

    world = IndexWorld(home)
    world.start("agent-index", "legacy")
    footprints = FakeFootprints(home, apps_plan)

    applied = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)
    assert applied["outcome"] == "applied", applied
    assert world.verbs == [
        ("agent-index", ("stop",), "legacy"),
        ("agent-index", ("restart",), "new"),
    ]
    assert all(lifecycle.admission_env() in env for env in world.environments)
    assert "agent-index" in world.running

    # Rollback (new -> legacy) stops new and restarts legacy with maintenance token.
    world.verbs.clear()
    world.environments.clear()
    rolled = run(migration.rollback, home, world.steps(footprints), enumerator=world.enumerate)
    assert rolled["outcome"] == "rolled-back", rolled
    assert world.verbs == [
        ("agent-index", ("stop",), "new"),
        ("agent-index", ("restart",), "legacy"),
    ]
    assert all(lifecycle.admission_env() in env for env in world.environments)

    # Failed switch triggers resume, restarting legacy agent-index with maintenance admission.
    world.verbs.clear()
    world.environments.clear()

    def fail_only_new(argv: Any, env: Any, timeout: float, log: Path) -> int:
        if not any(Path(str(arg)).name == gate_name for arg in argv) and argv[-1] == "restart":
            world.verbs.append(("agent-index", ("restart",), "new"))
            world.environments.append(dict(env))
            return 1
        return world.runner(argv, env, timeout, log)

    steps_fail = world.steps(footprints)
    steps_fail.runner = fail_only_new
    failed = run(migration.apply, home, steps_fail, enumerator=world.enumerate)
    assert failed["outcome"] == "failed", failed
    assert ("agent-index", ("stop",), "legacy") in world.verbs
    assert ("agent-index", ("restart",), "new") in world.verbs
    assert ("agent-index", ("restart",), "legacy") in world.verbs
    assert all(lifecycle.admission_env() in env for env in world.environments)

    # 3. Negative case: when agent-index is NOT running, migrate never stops or starts it.
    world_idle = IndexWorld(home)
    applied_idle = run(migration.apply, home, world_idle.steps(footprints), enumerator=world_idle.enumerate)
    assert applied_idle["outcome"] == "applied", applied_idle
    assert not any(app == "agent-index" for app, _verb, _side in world_idle.verbs)
    assert "agent-index" not in world_idle.running

    # 4. Both platform gates carry the lifecycle admission marker.
    repo_root = Path(__file__).resolve().parents[2]
    for name in ("runtime-gate.ps1", "runtime-gate.sh"):
        gate_file = repo_root / "plugins" / "agent-index" / "scripts" / name
        assert lifecycle.INDEX_LIFECYCLE_MARKER in gate_file.read_bytes()


def test_e31_normalized_backend_classifies_as_hosted_session_and_does_not_block_drain(
    home: Path,
) -> None:
    """E31: agent_worktrees.normalized_backend follows the move as a hosted session."""
    from worktree_manager import footprint_migration_processes as processes

    aw_root = home / ".agent-worktrees"
    win_py = str(aw_root / "versions" / "1.38.4-dev1" / "Scripts" / "python.exe")
    posix_py = str(aw_root / "versions" / "1.38.4-dev1" / "bin" / "python")
    bootstrap = aw_root / "versions" / "1.38.4-dev1" / ".runtime-bootstrap" / "runtime_launcher.py"
    direct_script = (
        aw_root / "versions" / "1.38.4-dev1" / "Lib" / "site-packages"
        / "agent_worktrees" / "normalized_backend.py"
    )
    uv_exe = str(home / ".local" / "bin" / "uv.exe")
    slot = home / ".copilot-extensions" / "apps" / "agent-worktrees" / "versions" / "1.38.4-dev1"

    hosted_cases = [
        ProcessInfo(
            pid=21688, parent=1, exe=win_py,
            cmdline=(
                f'"{win_py}" -I -m agent_worktrees.normalized_backend -- '
                r'C:\Users\example\bin\copilot.exe -C C:\worktree '
                "--allow-all --resume=00000000-0000-0000-0000-000000000001"
            ),
        ),
        ProcessInfo(
            pid=21689, parent=1, exe=posix_py,
            cmdline=(
                f"{posix_py} -I -m agent_worktrees.normalized_backend -- "
                "/usr/local/bin/copilot -C /worktree --resume=00000000-0000-0000-0000-000000000002"
            ),
            argv=(
                posix_py, "-I", "-m", "agent_worktrees.normalized_backend", "--",
                "/usr/local/bin/copilot", "-C", "/worktree",
            ),
        ),
        ProcessInfo(
            pid=21690, parent=1, exe=win_py,
            cmdline=(
                f'"{win_py}" -I -S -B "{bootstrap}" -m agent_worktrees.normalized_backend '
                "-- copilot.exe"
            ),
        ),
        ProcessInfo(
            pid=21691, parent=1, exe=win_py,
            cmdline=f'"{win_py}" -I "{direct_script}" -- copilot.exe',
        ),
        ProcessInfo(
            pid=21692, parent=1, exe=uv_exe,
            cmdline=(
                f'"{uv_exe}" run --no-sync --project "{slot}" python -I '
                "-m agent_worktrees.normalized_backend -- copilot.exe"
            ),
        ),
    ]
    for proc in hosted_cases:
        assert services.hosted_session(proc) is True, proc.cmdline
        record = services.classify(proc)
        assert record["class"] == "hosted-session", record
        assert record["advice"] == services.HOSTED_ADVICE

    # Negative cases: state-writing agent_worktrees commands or wrappers naming normalized_backend
    # only as an argument, inline -c code, unrelated scripts, or syncing uv run must NOT be hosted.
    non_hosted_cases = [
        ProcessInfo(
            pid=22001, parent=1, exe=win_py,
            cmdline=f'"{win_py}" -I -m agent_worktrees worktree-status-bundle --json',
        ),
        ProcessInfo(
            pid=22002, parent=1, exe=win_py,
            cmdline=(
                f'"{win_py}" -I -m agent_worktrees run -- '
                "python -m agent_worktrees.normalized_backend -- copilot.exe"
            ),
        ),
        ProcessInfo(
            pid=22003, parent=1, exe=win_py,
            cmdline=f'"{win_py}" -c "import agent_worktrees.normalized_backend"',
        ),
        ProcessInfo(
            pid=22004, parent=1, exe=win_py,
            cmdline=f'"{win_py}" "{aw_root / "other" / "normalized_backend.py"}" -- copilot.exe',
        ),
        ProcessInfo(
            pid=22005, parent=1, exe=uv_exe,
            cmdline=(
                f'"{uv_exe}" run --project "{slot}" python -I '
                "-m agent_worktrees.normalized_backend -- copilot.exe"
            ),
        ),
    ]
    for proc in non_hosted_cases:
        assert services.hosted_session(proc) is False, proc.cmdline
        assert services.classify(proc)["class"] != "hosted-session", proc.cmdline

    # Census & drain exclude all hosted_cases and hold all non_hosted_cases.
    found = processes.census(
        [aw_root, slot.parent.parent],
        enumerator=lambda: [*hosted_cases, *non_hosted_cases],
        self_pid=99999,
        hosted=services.hosted_session,
    )
    excluded_reasons = {proc.pid: reason for reason, proc in found.excluded}
    holder_pids = {proc.pid for proc in found.holders}
    for proc in hosted_cases:
        assert excluded_reasons[proc.pid] == "hosted-session"
        assert proc.pid not in holder_pids
    assert holder_pids == {proc.pid for proc in non_hosted_cases}

    # End-to-end apply succeeds with a live normalized_backend session running (no drain block).
    dispatch_profile(home)
    world = World(home)
    world.running["live-copilot-wrapper"] = hosted_cases[0]
    footprints = FakeFootprints(home, DISPATCH)
    applied = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)
    assert applied["outcome"] == "applied", applied
    assert "live-copilot-wrapper" in world.running


def test_e36_stdio_mcp_servers_classify_as_hosted_session_and_do_not_block_drain(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E36: stateless agent-mcp bridge/forward stdio MCP servers follow the move."""
    from _footprint_migration_fixtures import link_directory
    from worktree_manager import footprint_migration_hosted as hosted_mod
    from worktree_manager import footprint_migration_processes as processes

    dispatch_profile(home)
    mcp_root = home / ".agent-mcp"
    index_root = home / ".agent-index"
    stateless_cfg = mcp_root / "bridges" / "example.mcp.yaml"
    write(
        stateless_cfg,
        "name: example\nserver:\n  type: http\n  url: https://example.invalid/mcp\n",
    )
    http_storage_cfg = home / "configs" / "http-storage.mcp.yaml"
    write(
        http_storage_cfg,
        "name: http-storage\nserver:\n  type: http\n  url: https://example.invalid/mcp\n"
        "decorators:\n  - type: storage\n    backend: http\n    url: https://example.invalid/s\n",
    )
    external_dir = home / "external-mcp-storage"
    external_storage_cfg = home / "configs" / "external-storage.mcp.yaml"
    write(
        external_storage_cfg,
        "name: external-storage\nserver:\n  type: http\n  url: https://example.invalid/mcp\n"
        f"decorators:\n  - type: storage\n    backend: file\n    dir: {str(external_dir)!r}\n",
    )
    # Symlink / Windows junction pointing from an external path into ~/.agent-mcp/storage.
    real_storage_target = mcp_root / "storage"
    real_storage_target.mkdir(parents=True, exist_ok=True)
    linked_storage_dir = home / "linked-mcp-storage"
    link_directory(linked_storage_dir, real_storage_target)
    linked_storage_cfg = home / "configs" / "linked-storage.mcp.yaml"
    write(
        linked_storage_cfg,
        "name: linked-storage\nserver:\n  type: http\n  url: https://example.invalid/mcp\n"
        f"decorators:\n  - type: storage\n    backend: file\n    dir: {str(linked_storage_dir)!r}\n",
    )
    # Cross-application (~/.agent-vault) and registered project (~/.demo) storage dirs.
    cross_app_storage_cfg = home / "configs" / "cross-app-storage.mcp.yaml"
    write(
        cross_app_storage_cfg,
        "name: cross-app\nserver:\n  type: http\n  url: https://example.invalid/mcp\n"
        "decorators:\n  - type: storage\n    backend: file\n    dir: ~/.agent-vault/mcp-streams\n",
    )
    project_storage_cfg = home / "configs" / "project-storage.mcp.yaml"
    write(
        project_storage_cfg,
        "name: project-store\nserver:\n  type: http\n  url: https://example.invalid/mcp\n"
        "decorators:\n  - type: storage\n    backend: file\n    dir: ~/.demo/mcp-streams\n",
    )
    # Conflicting canonical (.copilot-extensions/agent-mcp/agents) vs legacy (.github/agents).
    repo_dir = home / "sample-repo"
    legacy_repo_cfg = repo_dir / ".github" / "agents" / "demo.json"
    canonical_repo_cfg = repo_dir / ".copilot-extensions" / "agent-mcp" / "agents" / "demo.json"
    write(legacy_repo_cfg, '{"server": {"type": "http", "url": "https://example.invalid/mcp"}}\n')
    write(
        canonical_repo_cfg,
        '{"server": {"type": "http", "url": "https://example.invalid/mcp"}, '
        '"decorators": [{"type": "storage"}]}\n',
    )
    # Bare name that only exists in installed-plugins (NOT user-space bridges/): must fail closed.
    write(
        home / ".copilot" / "installed-plugins" / "mkt" / "plug" / "mcp" / "plugin-only.yaml",
        "name: plugin-only\nserver:\n  type: http\n  url: https://example.invalid/mcp\n",
    )
    file_storage_cfg = home / "configs" / "file-storage.mcp.yaml"
    write(
        file_storage_cfg,
        "name: file-storage\nserver:\n  type: http\n  url: https://example.invalid/mcp\n"
        "decorators:\n  - type: storage\n",
    )
    in_root_storage_cfg = home / "configs" / "in-root-storage.mcp.yaml"
    write(
        in_root_storage_cfg,
        "name: in-root-storage\nserver:\n  type: http\n  url: https://example.invalid/mcp\n"
        "decorators:\n  - type: storage\n    backend: file\n    dir: ~/.agent-mcp/custom-store\n",
    )
    override_target_cfg = home / "configs" / "overridden.mcp.yaml"
    write(
        override_target_cfg,
        "name: overridden\nserver:\n  type: http\n  url: https://example.invalid/mcp\n",
    )
    write(
        mcp_root / "overrides" / "overridden.yaml",
        "decorators:\n  - type: storage\n",
    )
    # Relative catalog_cache.path in an override resolves against the original bridge config, not the override.
    nested_cfg = mcp_root / "bridges" / "nested" / "nested-demo.yaml"
    write(nested_cfg, "name: nested-demo\nserver:\n  type: stdio\n  command: [echo]\n")
    write(
        mcp_root / "overrides" / "nested-demo.yaml",
        "server:\n  catalog_cache:\n    enabled: true\n    path: ../../snapshot.json\n",
    )
    # Custom AGENT_MCP_HOME tenant override enabling storage (also exercised via '/link/../tenant'
    # lexical abspath normalization where 'link' points outside mcp_root).
    tenant_home = mcp_root / "tenant"
    write(
        tenant_home / "overrides" / "example.yaml",
        "decorators:\n  - type: storage\n",
    )
    elsewhere = home / "elsewhere"
    elsewhere.mkdir(parents=True, exist_ok=True)
    link_directory(mcp_root / "link", elsewhere)
    # Alternate process profile whose own ~/.agent-mcp/overrides/example.yaml enables storage.
    other_profile = home / "other-profile"
    write(
        other_profile / ".agent-mcp" / "overrides" / "example.yaml",
        "decorators:\n  - type: storage\n",
    )
    # Default catalog_cache: true and mapping omitting 'enabled' (defaults to True in resilience_config)
    # redirected via symlink/junction into ~/.agent-mcp/bridges.
    redirected_cache_home = home / "redirected-cache-home"
    redirected_cache_home.mkdir(parents=True, exist_ok=True)
    link_directory(redirected_cache_home / "catalog-cache", mcp_root / "bridges")
    default_cache_cfg = home / "configs" / "default-cache.mcp.yaml"
    write(
        default_cache_cfg,
        "name: default-cache\nserver:\n  type: stdio\n  command: [echo]\n  catalog_cache: true\n",
    )
    omitted_enabled_cache_cfg = home / "configs" / "omitted-enabled-cache.mcp.yaml"
    write(
        omitted_enabled_cache_cfg,
        "name: omitted-enabled-cache\nserver:\n  type: stdio\n  command: [echo]\n"
        "  catalog_cache:\n    ttl: 600\n",
    )
    # Shared token-cache redirected via symlink/junction into another migrated root (~/.agent-vault).
    redirected_token_home = home / "redirected-token-home"
    redirected_token_home.mkdir(parents=True, exist_ok=True)
    vault_auth_dir = home / ".agent-vault" / "mcp-auth"
    vault_auth_dir.mkdir(parents=True, exist_ok=True)
    link_directory(redirected_token_home / "token-cache", vault_auth_dir)
    shared_token_cfg = home / "configs" / "shared-token.mcp.yaml"
    write(
        shared_token_cfg,
        "name: shared-token\nserver:\n  type: http\n  url: https://example.invalid/mcp\n"
        "auth:\n  kind: entra\n  resource: https://example.invalid\n"
        "  cache:\n    scope: shared\n",
    )
    # String cache policy (cache: memory) is valid and stateless.
    str_cache_cfg = home / "configs" / "string-cache.mcp.yaml"
    write(
        str_cache_cfg,
        "name: string-cache\nserver:\n  type: http\n  url: https://example.invalid/mcp\n"
        "auth:\n  kind: entra\n  resource: https://example.invalid\n  cache: memory\n",
    )
    # server.url_secrets with redirected token-cache must fail closed.
    url_secret_cfg = home / "configs" / "url-secret.mcp.yaml"
    write(
        url_secret_cfg,
        "name: url-secret\nserver:\n  type: http\n  url: https://example.invalid/{tok}\n"
        "  url_secrets:\n    tok:\n      kind: entra\n      cache: shared\n",
    )
    bad_cache_cfg = home / "configs" / "custom-cache.mcp.yaml"
    write(
        bad_cache_cfg,
        "name: custom-cache\nserver:\n  type: stdio\n  command: [echo]\n"
        "  catalog_cache:\n    enabled: true\n    path: ~/.agent-mcp/bridges/snap.json\n",
    )
    named_cfg = mcp_root / "bridges" / "named.yaml"
    write(named_cfg, "name: named\nserver:\n  type: http\n  url: https://example.invalid/mcp\n")

    # Synthetic PIDs have no real OS process: default synthetic env carries the owner's profile
    # with a start time after config setup (steady state), while specific PIDs exercise custom
    # AGENT_MCP_HOME, '~/tenant' literal refusal, '/link/../tenant' abspath normalization,
    # alternate process profile, redirected default catalog-cache, post-startup edits, and
    # unreadable/profileless env fail-closed behavior.
    base_env = {"HOME": str(home), "USERPROFILE": str(home)}
    steady_start_ns = time.time_ns() + 10_000_000_000
    pre_edit_start_ns = stateless_cfg.stat().st_mtime_ns - 10_000_000_000
    custom_contexts: dict[int, tuple[dict[str, str], int] | None] = {
        32028: ({**base_env, "AGENT_MCP_HOME": str(tenant_home)}, steady_start_ns),
        32029: None,  # unreadable process environment -> fail closed
        32030: ({**base_env, "AGENT_MCP_HOME": "relative-home"}, steady_start_ns),
        32037: ({**base_env, "AGENT_MCP_HOME": "~/tenant"}, steady_start_ns),
        32038: (base_env, pre_edit_start_ns),  # config edited after process started -> fail closed
        32040: ({**base_env, "AGENT_MCP_HOME": str(mcp_root / "link" / ".." / "tenant")}, steady_start_ns),
        32041: ({"HOME": str(other_profile), "USERPROFILE": str(other_profile)}, steady_start_ns),
        32042: ({}, steady_start_ns),  # missing HOME/USERPROFILE -> fail closed
        32043: ({**base_env, "AGENT_MCP_HOME": str(redirected_cache_home)}, steady_start_ns),
        32044: ({**base_env, "AGENT_MCP_HOME": str(redirected_cache_home)}, steady_start_ns),
        32045: ({**base_env, "AGENT_MCP_HOME": str(redirected_token_home)}, steady_start_ns),
        32046: ({**base_env, "AGENT_MCP_HOME": str(redirected_token_home)}, steady_start_ns),
    }
    monkeypatch.setattr(
        hosted_mod,
        "read_process_context",
        lambda proc: (
            custom_contexts[proc.pid] if proc.pid in custom_contexts else (base_env, steady_start_ns)
        ),
    )

    mcp_win_py = str(mcp_root / "versions" / "0.5.0-dev1" / ".venv" / "Scripts" / "python.exe")
    mcp_posix_py = str(mcp_root / "versions" / "0.5.0-dev1" / ".venv" / "bin" / "python")
    mcp_bootstrap = (
        mcp_root / "versions" / "0.5.0-dev1" / ".runtime-bootstrap" / "runtime_launcher.py"
    )
    mcp_cmd_errors = str(mcp_root / "bin" / "command-errors.pyz")
    mcp_win_exe = str(mcp_root / "versions" / "0.5.0-dev1" / ".venv" / "Scripts" / "agent-mcp.exe")
    mcp_posix_bin = str(mcp_root / "versions" / "0.5.0-dev1" / ".venv" / "bin" / "agent-mcp")
    mcp_script_py = str(
        mcp_root / "versions" / "0.5.0-dev1" / ".venv" / "Scripts" / "agent-mcp-script.py"
    )
    mcp_main_py = str(
        mcp_root / "versions" / "0.5.0-dev1" / ".venv" / "Lib" / "site-packages"
        / "agent_mcp" / "__main__.py"
    )
    mcp_ps1 = str(mcp_root / "bin" / "agent-mcp.ps1")
    mcp_cmd = str(mcp_root / "bin" / "agent-mcp.cmd")
    mcp_sh = str(mcp_root / "bin" / "agent-mcp")
    idx_win_py = str(index_root / "versions" / "0.4.0" / ".venv" / "Scripts" / "python.exe")
    uv_exe = str(home / ".local" / "bin" / "uv.exe")
    mcp_slot = home / ".copilot-extensions" / "apps" / "agent-mcp" / "versions" / "0.5.0-dev1"
    cfg_str = str(stateless_cfg)

    hosted_cases = [
        ProcessInfo(
            pid=31001, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" "{cfg_str}"',
        ),
        ProcessInfo(
            pid=31002, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{cfg_str}"',
        ),
        ProcessInfo(
            pid=31003, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp.__main__ --log-level warning bridge named',
        ),
        ProcessInfo(
            pid=31004, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp --log-level=debug forward --config "{cfg_str}"',
        ),
        ProcessInfo(
            pid=31005, parent=1, exe=mcp_posix_py,
            cmdline=f"{mcp_posix_py} -m agent_mcp bridge --config {cfg_str}",
            argv=(mcp_posix_py, "-m", "agent_mcp", "bridge", "--config", cfg_str),
        ),
        ProcessInfo(
            pid=31006, parent=1, exe=mcp_win_py,
            cmdline=(
                f'"{mcp_win_py}" -I -S -B "{mcp_bootstrap}" -m agent_mcp '
                f'bridge --config "{cfg_str}"'
            ),
        ),
        ProcessInfo(
            pid=31007, parent=1, exe=mcp_win_exe,
            cmdline=f'"{mcp_win_exe}" bridge --config "{cfg_str}"',
        ),
        ProcessInfo(
            pid=31008, parent=1, exe=mcp_posix_bin,
            cmdline=f"{mcp_posix_bin} forward named",
            argv=(mcp_posix_bin, "forward", "named"),
        ),
        ProcessInfo(
            pid=31009, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" "{mcp_script_py}" bridge --config "{cfg_str}"',
        ),
        ProcessInfo(
            pid=31010, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" "{mcp_main_py}" bridge --config "{cfg_str}"',
        ),
        ProcessInfo(
            pid=31011, parent=1, exe=uv_exe,
            cmdline=(
                f'"{uv_exe}" run --no-sync --project "{mcp_slot}" python '
                f'-m agent_mcp "bridge" "--config" "{cfg_str}"'
            ),
        ),
        ProcessInfo(
            pid=31012, parent=1, exe=uv_exe,
            cmdline=(
                f'"{uv_exe}" run --no-sync --project "{mcp_slot}" '
                f'agent-mcp bridge --config "{cfg_str}"'
            ),
        ),
        ProcessInfo(
            pid=31013, parent=1, exe="pwsh.exe",
            cmdline=(
                f'pwsh.exe -NoProfile -ExecutionPolicy Bypass -File "{mcp_ps1}" '
                f'bridge --config "{cfg_str}"'
            ),
        ),
        ProcessInfo(
            pid=31014, parent=1, exe="/bin/sh",
            cmdline=f'/bin/sh "{mcp_sh}" forward --config "{cfg_str}"',
            argv=("/bin/sh", mcp_sh, "forward", "--config", cfg_str),
        ),
        # Windows cmd.exe batch-launcher parent forms (bare, outer-quoted, explicit .cmd, double-quoted).
        ProcessInfo(
            pid=31015, parent=1, exe=r"C:\Windows\System32\cmd.exe",
            cmdline=f'C:\\Windows\\System32\\cmd.exe /d /s /c agent-mcp bridge --config "{cfg_str}"',
        ),
        ProcessInfo(
            pid=31016, parent=1, exe=r"C:\Windows\System32\cmd.exe",
            cmdline=f'cmd.exe /d /s /c "agent-mcp bridge --config {cfg_str}"',
        ),
        ProcessInfo(
            pid=31017, parent=1, exe=r"C:\Windows\System32\cmd.exe",
            cmdline=f'cmd.exe /d /c "{mcp_cmd}" bridge --config "{cfg_str}"',
        ),
        ProcessInfo(
            pid=31018, parent=1, exe=r"C:\Windows\System32\cmd.exe",
            cmdline=f'cmd.exe /d /s /c ""{mcp_cmd}" bridge --config "{cfg_str}""',
        ),
        ProcessInfo(
            pid=31019, parent=1, exe=r"C:\Windows\System32\cmd.exe",
            cmdline=f'cmd.exe /d /s /c "agent-mcp bridge --config {cfg_str}"',
            argv=("cmd.exe", "/d", "/s", "/c", f"agent-mcp bridge --config {cfg_str}"),
        ),
        # Storage decorator with HTTP backend or file dir genuinely outside all migrated roots.
        ProcessInfo(
            pid=31020, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{http_storage_cfg}"',
        ),
        ProcessInfo(
            pid=31021, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{external_storage_cfg}"',
        ),
        # Shipped runtime-gate command-errors.pyz archive (direct and retained-bootstrap forms).
        ProcessInfo(
            pid=31022, parent=1, exe=mcp_win_py,
            cmdline=(
                f'"{mcp_win_py}" "{mcp_cmd_errors}" run agent-mcp agent-mcp-runtime '
                f'agent_mcp -- bridge --config "{cfg_str}"'
            ),
        ),
        ProcessInfo(
            pid=31023, parent=1, exe=mcp_posix_py,
            cmdline=(
                f'{mcp_posix_py} -I -S -B "{mcp_bootstrap}" "{mcp_cmd_errors}" '
                "run agent-mcp agent-mcp-runtime agent_mcp -- forward named"
            ),
            argv=(
                mcp_posix_py, "-I", "-S", "-B", str(mcp_bootstrap), mcp_cmd_errors,
                "run", "agent-mcp", "agent-mcp-runtime", "agent_mcp", "--", "forward", "named",
            ),
        ),
        # String cache policy (cache: memory) is valid and stateless.
        ProcessInfo(
            pid=31024, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{str_cache_cfg}"',
        ),
    ]
    for proc in hosted_cases:
        assert services.hosted_session(proc, home=home) is True, proc.cmdline
        record = services.classify(proc, home=home)
        assert record["class"] == "hosted-session", record
        assert record["advice"] == services.HOSTED_ADVICE

    non_hosted_cases = [
        ProcessInfo(
            pid=32001, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp setup',
        ),
        ProcessInfo(
            pid=32002, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp install',
        ),
        ProcessInfo(
            pid=32003, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp config',
        ),
        ProcessInfo(
            pid=32004, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp run -- python -m agent_mcp bridge --config "{cfg_str}"',
        ),
        ProcessInfo(
            pid=32005, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp materialize named',
        ),
        ProcessInfo(
            pid=32006, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp serve --socket "{mcp_root / "serve.sock"}"',
        ),
        ProcessInfo(
            pid=32007, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -c "import agent_mcp; print(\'bridge\')"',
        ),
        ProcessInfo(
            pid=32008, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp --log-level bridge',
        ),
        ProcessInfo(
            pid=32009, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp --version bridge',
        ),
        ProcessInfo(
            pid=32010, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp -- bridge',
        ),
        ProcessInfo(
            pid=32011, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" "{mcp_root / "other" / "agent-mcp.py"}" bridge --config "{cfg_str}"',
        ),
        ProcessInfo(
            pid=32012, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" "{mcp_root / "other" / "agent_mcp.py"}" bridge --config "{cfg_str}"',
        ),
        ProcessInfo(
            pid=32013, parent=1, exe=uv_exe,
            cmdline=(
                f'"{uv_exe}" run --project "{mcp_slot}" python '
                f'-m agent_mcp bridge --config "{cfg_str}"'
            ),
        ),
        ProcessInfo(
            pid=32014, parent=1, exe="pwsh.exe",
            cmdline=f'pwsh.exe -Command "& \'{mcp_ps1}\' bridge --config \'{cfg_str}\'"',
        ),
        ProcessInfo(
            pid=32015, parent=1, exe="/bin/bash",
            cmdline=f'/bin/bash -c "{mcp_sh} bridge --config {cfg_str}"',
        ),
        # Compound / interactive / malformed cmd.exe invocations MUST NOT be exempted.
        ProcessInfo(
            pid=32016, parent=1, exe=r"C:\Windows\System32\cmd.exe",
            cmdline=f'cmd.exe /d /s /c "agent-mcp bridge --config {cfg_str} && echo done"',
        ),
        ProcessInfo(
            pid=32017, parent=1, exe=r"C:\Windows\System32\cmd.exe",
            cmdline=f'cmd.exe /d /s /c "agent-mcp bridge --config {cfg_str} | more"',
        ),
        ProcessInfo(
            pid=32018, parent=1, exe=r"C:\Windows\System32\cmd.exe",
            cmdline=f'cmd.exe /d /s /c "agent-mcp bridge --config {cfg_str} > log.txt"',
        ),
        ProcessInfo(
            pid=32019, parent=1, exe=r"C:\Windows\System32\cmd.exe",
            cmdline=f'cmd.exe /d /k "agent-mcp bridge --config {cfg_str}"',
        ),
        ProcessInfo(
            pid=32020, parent=1, exe=r"C:\Windows\System32\cmd.exe",
            cmdline=f'cmd.exe /d /s /c "{mcp_cmd}" bridge --config %USERPROFILE%\\.agent-mcp\\bridges\\example.mcp.yaml',
        ),
        # Stateful FileBackend storage configs, overrides, custom cache paths, and unresolvable configs fail closed.
        ProcessInfo(
            pid=32021, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{file_storage_cfg}"',
        ),
        ProcessInfo(
            pid=32022, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{in_root_storage_cfg}"',
        ),
        ProcessInfo(
            pid=32023, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{override_target_cfg}"',
        ),
        ProcessInfo(
            pid=32024, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{bad_cache_cfg}"',
        ),
        ProcessInfo(
            pid=32025, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config relative.mcp.yaml',
        ),
        ProcessInfo(
            pid=32026, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge missing-bridge',
        ),
        # agent-index mcp does not follow the footprint selector, so it stays non-hosted.
        ProcessInfo(
            pid=32027, parent=1, exe=idx_win_py,
            cmdline=f'"{idx_win_py}" -m agent_index mcp',
        ),
        # Effective AGENT_MCP_HOME tenant override, unreadable env, and relative AGENT_MCP_HOME fail closed.
        ProcessInfo(
            pid=32028, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{cfg_str}"',
        ),
        ProcessInfo(
            pid=32029, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{cfg_str}"',
        ),
        ProcessInfo(
            pid=32030, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{cfg_str}"',
        ),
        # Symlink/junction pointing into migrated storage root.
        ProcessInfo(
            pid=32031, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{linked_storage_cfg}"',
        ),
        # Cross-application (~/.agent-vault) and registered project (~/.demo) storage roots.
        ProcessInfo(
            pid=32032, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{cross_app_storage_cfg}"',
        ),
        ProcessInfo(
            pid=32033, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{project_storage_cfg}"',
        ),
        # Legacy .github/agents path shadowed by stateful canonical .copilot-extensions/agent-mcp/agents.
        ProcessInfo(
            pid=32034, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{legacy_repo_cfg}"',
        ),
        # Bare name present only in installed-plugins (no user-space bridge): fail closed.
        ProcessInfo(
            pid=32035, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge plugin-only',
        ),
        # Override relative catalog_cache.path resolved against original nested config lands in ~/.agent-mcp.
        ProcessInfo(
            pid=32036, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{nested_cfg}"',
        ),
        # Literal '~/tenant' AGENT_MCP_HOME is relative in agent_mcp.home.default_home_dir() -> fail closed.
        ProcessInfo(
            pid=32037, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{cfg_str}"',
        ),
        # Stateful-at-start -> edited-to-stateless-on-disk after process started -> fail closed.
        ProcessInfo(
            pid=32038, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{cfg_str}"',
        ),
        # Non-bridge command-errors.pyz invocations (setup verb / resolve picker) stay non-hosted.
        ProcessInfo(
            pid=32039, parent=1, exe=mcp_win_py,
            cmdline=(
                f'"{mcp_win_py}" "{mcp_cmd_errors}" run agent-mcp agent-mcp-runtime '
                "agent_mcp -- setup"
            ),
        ),
        # Lexical abspath normalization of AGENT_MCP_HOME='/.../link/../tenant' finds tenant override.
        ProcessInfo(
            pid=32040, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{cfg_str}"',
        ),
        # Alternate process profile's own overrides enable storage -> fail closed.
        ProcessInfo(
            pid=32041, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{cfg_str}"',
        ),
        # Process env missing HOME/USERPROFILE -> fail closed.
        ProcessInfo(
            pid=32042, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{cfg_str}"',
        ),
        # Enabled default catalog_cache: true and omitted-enabled mapping redirected into ~/.agent-mcp/bridges.
        ProcessInfo(
            pid=32043, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{default_cache_cfg}"',
        ),
        ProcessInfo(
            pid=32044, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{omitted_enabled_cache_cfg}"',
        ),
        # Shared token-cache symlinked/junctioned into ~/.agent-vault/mcp-auth -> fail closed.
        ProcessInfo(
            pid=32045, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{shared_token_cfg}"',
        ),
        # server.url_secrets with redirected token-cache -> fail closed.
        ProcessInfo(
            pid=32046, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp bridge --config "{url_secret_cfg}"',
        ),
    ]
    for proc in non_hosted_cases:
        assert services.hosted_session(proc, home=home) is False, proc.cmdline
        assert services.classify(proc, home=home)["class"] != "hosted-session", proc.cmdline

    # Parent/child Windows launch chain (cmd.exe -> pwsh.exe -> python.exe) verified together in census.
    cmd_parent = ProcessInfo(
        pid=33001, parent=1, exe=r"C:\Windows\System32\cmd.exe",
        cmdline=f'C:\\Windows\\System32\\cmd.exe /d /s /c "{mcp_cmd}" bridge --config "{cfg_str}"',
    )
    pwsh_mid = ProcessInfo(
        pid=33002, parent=33001, exe="pwsh.exe",
        cmdline=f'pwsh.exe -NoProfile -ExecutionPolicy Bypass -File "{mcp_ps1}" bridge --config "{cfg_str}"',
    )
    py_child = ProcessInfo(
        pid=33003, parent=33002, exe=mcp_win_py,
        cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" "{cfg_str}"',
    )
    all_hosted = [*hosted_cases, cmd_parent, pwsh_mid, py_child]

    found = processes.census(
        [mcp_root, mcp_slot.parent.parent, index_root],
        enumerator=lambda: [*all_hosted, *non_hosted_cases],
        self_pid=99999,
        hosted=lambda proc: services.hosted_session(proc, home=home),
    )
    excluded_reasons = {proc.pid: reason for reason, proc in found.excluded}
    holder_pids = {proc.pid for proc in found.holders}
    for proc in all_hosted:
        assert excluded_reasons[proc.pid] == "hosted-session", proc.cmdline
        assert proc.pid not in holder_pids
    assert holder_pids == {proc.pid for proc in non_hosted_cases}

    # Storage-enabled bridge MUST block drain before copy (stopped-before-copy).
    write(mcp_root / "catalog-cache" / "abc123.json", '{"schema_version": 1}\n')
    storage_world = World(home)
    storage_world.running["stateful-mcp-bridge"] = ProcessInfo(
        pid=34001, parent=1, exe=mcp_win_py,
        cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" "{file_storage_cfg}"',
    )
    blocked = run(
        migration.apply, home,
        storage_world.steps(FakeFootprints(home, DISPATCH)),
        enumerator=storage_world.enumerate,
    )
    assert blocked["outcome"] == "stopped-before-copy", blocked

    # End-to-end apply succeeds with the full stateless cmd -> pwsh -> python launch chain running,
    # migrates durable bridge config, excludes catalog-cache, and subsequent rollback planning
    # still recognizes the pre-copy outgoing launcher as hosted (no incoming-writers refusal).
    pre_copy_start_ns = time.time_ns() - 10_000_000_000
    os.utime(stateless_cfg, ns=(pre_copy_start_ns - 5_000_000_000, pre_copy_start_ns - 5_000_000_000))
    os.utime(mcp_root / "overrides", ns=(pre_copy_start_ns - 5_000_000_000, pre_copy_start_ns - 5_000_000_000))
    bare_cmd = ProcessInfo(
        pid=33004, parent=1, exe=r"C:\Windows\System32\cmd.exe",
        cmdline=f'cmd.exe /d /s /c "agent-mcp bridge --config {cfg_str}"',
    )
    custom_contexts[33004] = (base_env, pre_copy_start_ns)
    world = World(home)
    world.running["live-mcp-cmd"] = cmd_parent
    world.running["live-mcp-bare-cmd"] = bare_cmd
    world.running["live-mcp-pwsh"] = pwsh_mid
    world.running["live-mcp-bridge"] = py_child
    footprints = FakeFootprints(home, DISPATCH)
    applied = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)
    assert applied["outcome"] == "applied", applied
    assert {"live-mcp-cmd", "live-mcp-bare-cmd", "live-mcp-pwsh", "live-mcp-bridge"} <= set(world.running)
    apps = home / ".copilot-extensions" / "apps"
    assert (apps / "agent-mcp" / "bridges" / "example.mcp.yaml").read_text(encoding="utf-8") == (
        "name: example\nserver:\n  type: http\n  url: https://example.invalid/mcp\n"
    )
    assert not (apps / "agent-mcp" / "catalog-cache").exists()
    # Rollback plan after forward apply must not reject the pre-copy outgoing launcher.
    rollback_plan = run(
        migration.plan, home, world.steps(footprints), enumerator=world.enumerate,
    )
    assert rollback_plan["direction"] == "new-to-legacy", rollback_plan
    assert not any(r.get("reason") == "incoming-writers-running" for r in rollback_plan.get("refusals", [])), rollback_plan


def test_e36_hosted_session_cache_reuses_invalidates_and_backs_off(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E36: HostedSessionCache avoids repeated YAML parses across drain polls and invalidates on edits."""
    from worktree_manager import footprint_migration_hosted as hosted_mod

    mcp_root = home / ".agent-mcp"
    cfg = mcp_root / "bridges" / "cached.mcp.yaml"
    write(cfg, "name: cached\nserver:\n  type: http\n  url: https://example.invalid/mcp\n")
    py = str(mcp_root / "versions" / "0.5.0-dev1" / ".venv" / "Scripts" / "python.exe")
    proc = ProcessInfo(
        pid=35001, parent=1, exe=py,
        cmdline=f'"{py}" -m agent_mcp bridge --config "{cfg}"',
    )
    missing_proc = ProcessInfo(
        pid=35002, parent=1, exe=py,
        cmdline=f'"{py}" -m agent_mcp bridge --config "{mcp_root / "bridges" / "absent.yaml"}"',
    )

    clock = [100.0]
    base_env = {"HOME": str(home), "USERPROFILE": str(home)}
    steady_start_ns = cfg.stat().st_mtime_ns + 10_000_000_000
    cache = hosted_mod.HostedSessionCache(
        ttl_seconds=5.0, backoff_base=1.0, backoff_max=4.0,
        monotonic=lambda: clock[0], context_reader=lambda _p: (base_env, steady_start_ns),
    )
    read_calls = 0
    original_read = hosted_mod._read_mapping

    def counting_read(path: Path) -> dict[str, Any] | None:
        nonlocal read_calls
        read_calls += 1
        return original_read(path)

    monkeypatch.setattr(hosted_mod, "_read_mapping", counting_read)

    # 5 rapid drain polls within TTL parse the config only once.
    for step in range(5):
        clock[0] = 100.0 + step * 0.5
        assert services.hosted_session(proc, home=home, cache=cache) is True
    assert read_calls == 1

    # Editing the config to add FileBackend storage invalidates immediately even within TTL.
    write(
        cfg,
        "name: cached\nserver:\n  type: http\n  url: https://example.invalid/mcp\n"
        "decorators:\n  - type: storage\n",
    )
    clock[0] = 102.5
    assert services.hosted_session(proc, home=home, cache=cache) is False
    assert read_calls == 2

    # Deleting overrides/ after process startup leaves removal evidence on the parent root mtime,
    # keeping the process non-hosted even when overrides/ no longer exists on disk.
    removal_home = home / "removal-case"
    removal_cfg = removal_home / ".agent-mcp" / "bridges" / "rm.mcp.yaml"
    write(removal_cfg, "name: rm\nserver:\n  type: http\n  url: https://example.invalid/mcp\n")
    ov_dir = removal_home / ".agent-mcp" / "overrides"
    ov_dir.mkdir(parents=True, exist_ok=True)
    # Process started after overrides/ existed, then overrides/ was removed afterwards.
    parent_before_ns = (removal_home / ".agent-mcp").stat().st_mtime_ns
    os.utime(removal_cfg, ns=(parent_before_ns - 5_000_000_000, parent_before_ns - 5_000_000_000))
    os.utime(ov_dir, ns=(parent_before_ns - 5_000_000_000, parent_before_ns - 5_000_000_000))
    os.utime(
        removal_home / ".agent-mcp",
        ns=(parent_before_ns - 5_000_000_000, parent_before_ns - 5_000_000_000),
    )
    started_before_delete_ns = parent_before_ns - 2_000_000_000
    removal_env = {"HOME": str(removal_home), "USERPROFILE": str(removal_home)}
    removal_proc = ProcessInfo(
        pid=35003, parent=1, exe=py,
        cmdline=f'"{py}" -m agent_mcp bridge --config "{removal_cfg}"',
    )
    removal_cache = hosted_mod.HostedSessionCache(
        ttl_seconds=5.0, monotonic=lambda: clock[0],
        context_reader=lambda _p: (removal_env, started_before_delete_ns),
    )
    assert services.hosted_session(removal_proc, home=removal_home, cache=removal_cache) is True
    ov_dir.rmdir()
    # Removing overrides/ updates ~/.agent-mcp mtime >= started_before_delete_ns -> fail closed.
    assert services.hosted_session(removal_proc, home=removal_home, cache=removal_cache) is False

    # Session that started BEFORE staging (with no overrides/ dir): staging the incoming
    # apps/agent-mcp root must NOT reject the unchanged outgoing session.
    pre_stage_home = home / "pre-stage-case"
    pre_stage_root = pre_stage_home / ".agent-mcp"
    pre_stage_cfg = pre_stage_root / "bridges" / "live.mcp.yaml"
    write(pre_stage_cfg, "name: live\nserver:\n  type: http\n  url: https://example.invalid/mcp\n")
    old_ts = pre_stage_cfg.stat().st_mtime_ns - 5_000_000_000
    os.utime(pre_stage_cfg, ns=(old_ts, old_ts))
    os.utime(pre_stage_root, ns=(old_ts, old_ts))
    session_start_ns = old_ts + 1_000_000_000
    # After session start: migration stages incoming apps/agent-mcp.
    write(
        pre_stage_home / ".copilot-extensions" / "apps" / "agent-mcp" / "current-version",
        "0.5.0-dev1\n",
    )
    pre_stage_env = {"HOME": str(pre_stage_home), "USERPROFILE": str(pre_stage_home)}
    pre_stage_cache = hosted_mod.HostedSessionCache(
        ttl_seconds=5.0, monotonic=lambda: clock[0],
        context_reader=lambda _p: (pre_stage_env, session_start_ns),
    )
    pre_stage_cmd = ProcessInfo(
        pid=35004, parent=1, exe=r"C:\Windows\System32\cmd.exe",
        cmdline=f'cmd.exe /d /s /c "agent-mcp bridge --config {pre_stage_cfg}"',
    )
    pre_stage_py = ProcessInfo(
        pid=35005, parent=35004, exe=py,
        cmdline=f'"{py}" -m agent_mcp bridge --config "{pre_stage_cfg}"',
    )
    assert services.hosted_session(pre_stage_cmd, home=pre_stage_home, cache=pre_stage_cache) is True
    assert services.hosted_session(pre_stage_py, home=pre_stage_home, cache=pre_stage_cache) is True

    # Deletion of overrides/ followed by a serve.log write BEFORE the cache's first observation
    # MUST stay held (fail closed; serve.log never discards an ambiguous override deletion).
    del_log_home = home / "del-then-log-case"
    del_log_root = del_log_home / ".agent-mcp"
    del_log_cfg = del_log_root / "bridges" / "demo.mcp.yaml"
    write(del_log_cfg, "name: demo\nserver:\n  type: http\n  url: https://example.invalid/mcp\n")
    del_log_ov = del_log_root / "overrides"
    del_log_ov.mkdir(parents=True, exist_ok=True)
    del_old_ts = del_log_cfg.stat().st_mtime_ns - 5_000_000_000
    os.utime(del_log_cfg, ns=(del_old_ts, del_old_ts))
    os.utime(del_log_ov, ns=(del_old_ts, del_old_ts))
    os.utime(del_log_root, ns=(del_old_ts, del_old_ts))
    del_start_ns = del_old_ts + 1_000_000_000
    del_log_ov.rmdir()
    write(del_log_root / "serve.log", "noise after override deletion\n")
    del_log_env = {"HOME": str(del_log_home), "USERPROFILE": str(del_log_home)}
    del_log_proc = ProcessInfo(
        pid=35006, parent=1, exe=py,
        cmdline=f'"{py}" -m agent_mcp bridge --config "{del_log_cfg}"',
    )
    del_log_cache = hosted_mod.HostedSessionCache(
        ttl_seconds=5.0, monotonic=lambda: clock[0],
        context_reader=lambda _p: (del_log_env, del_start_ns),
    )
    assert services.hosted_session(del_log_proc, home=del_log_home, cache=del_log_cache) is False

    # Within-TTL retargeting of a storage symlink/junction into a migrated root invalidates cache immediately.
    from _footprint_migration_fixtures import link_directory

    retarget_home = home / "retarget-case"
    retarget_root = retarget_home / ".agent-mcp"
    retarget_safe_target = retarget_home / "safe-storage-target"
    retarget_safe_target.mkdir(parents=True, exist_ok=True)
    retarget_migrated_target = retarget_root / "storage"
    retarget_migrated_target.mkdir(parents=True, exist_ok=True)
    retarget_link = retarget_home / "storage-link"
    link_directory(retarget_link, retarget_safe_target)
    retarget_cfg = retarget_root / "bridges" / "retarget.mcp.yaml"
    write(
        retarget_cfg,
        "name: retarget\nserver:\n  type: http\n  url: https://example.invalid/mcp\n"
        f"decorators:\n  - type: storage\n    backend: file\n    dir: {str(retarget_link)!r}\n",
    )
    retarget_start_ns = time.time_ns() + 10_000_000_000
    retarget_env = {"HOME": str(retarget_home), "USERPROFILE": str(retarget_home)}
    retarget_proc = ProcessInfo(
        pid=35007, parent=1, exe=py,
        cmdline=f'"{py}" -m agent_mcp bridge --config "{retarget_cfg}"',
    )
    retarget_cache = hosted_mod.HostedSessionCache(
        ttl_seconds=5.0, monotonic=lambda: clock[0],
        context_reader=lambda _p: (retarget_env, retarget_start_ns),
    )
    clock[0] = 300.0
    assert services.hosted_session(retarget_proc, home=retarget_home, cache=retarget_cache) is True
    # Retarget symlink/junction into ~/.agent-mcp/storage without editing retarget_cfg.
    if retarget_link.is_symlink():
        retarget_link.unlink()
    else:
        os.rmdir(retarget_link)
    link_directory(retarget_link, retarget_migrated_target)
    clock[0] = 300.5  # still well within 5.0s TTL!
    assert services.hosted_session(retarget_proc, home=retarget_home, cache=retarget_cache) is False

    # Config symlink/linked-dir retargeted to an older stateless file after startup MUST fail closed.
    cfg_retarget_home = home / "cfg-retarget-case"
    old_stateless_dir = cfg_retarget_home / "old-stateless"
    old_stateless_cfg = old_stateless_dir / "demo.mcp.yaml"
    write(old_stateless_cfg, "name: demo\nserver:\n  type: http\n  url: https://example.invalid/mcp\n")
    very_old_ts = old_stateless_cfg.stat().st_mtime_ns - 20_000_000_000
    os.utime(old_stateless_cfg, ns=(very_old_ts, very_old_ts))
    stateful_dir = cfg_retarget_home / "stateful-dir"
    write(
        stateful_dir / "demo.mcp.yaml",
        "name: demo\nserver:\n  type: http\n  url: https://example.invalid/mcp\n"
        "decorators:\n  - type: storage\n",
    )
    cfg_link_dir = cfg_retarget_home / "active-cfg"
    link_directory(cfg_link_dir, stateful_dir)
    (cfg_retarget_home / ".agent-mcp" / "overrides").mkdir(parents=True, exist_ok=True)
    os.utime(
        cfg_retarget_home / ".agent-mcp" / "overrides",
        ns=(very_old_ts, very_old_ts),
    )
    cfg_start_ns = very_old_ts + 5_000_000_000
    # After startup: retarget directory link from stateful_dir -> pre-existing older old_stateless_dir!
    if cfg_link_dir.is_symlink():
        cfg_link_dir.unlink()
    else:
        os.rmdir(cfg_link_dir)
    link_directory(cfg_link_dir, old_stateless_dir)
    cfg_retarget_env = {"HOME": str(cfg_retarget_home), "USERPROFILE": str(cfg_retarget_home)}
    cfg_retarget_proc = ProcessInfo(
        pid=35008, parent=1, exe=py,
        cmdline=f'"{py}" -m agent_mcp bridge --config "{cfg_link_dir / "demo.mcp.yaml"}"',
    )
    cfg_retarget_cache = hosted_mod.HostedSessionCache(
        ttl_seconds=5.0, monotonic=lambda: clock[0],
        context_reader=lambda _p: (cfg_retarget_env, cfg_start_ns),
    )
    assert services.hosted_session(cfg_retarget_proc, home=cfg_retarget_home, cache=cfg_retarget_cache) is False

    # On Windows, HOME alone without USERPROFILE or HOMEDRIVE+HOMEPATH must NOT resolve a profile.
    if os.name == "nt":
        assert hosted_mod._process_profile_home({"HOME": str(home)}) is None
        assert hosted_mod._process_profile_home({"USERPROFILE": str(home)}) == Path(os.path.abspath(str(home)))

    # Bare wrapper predating a selector switch caches startup-home journal inference across drain polls.
    import json

    wrap_home = home / "wrap-cache-case"
    wrap_cfg = wrap_home / ".agent-mcp" / "bridges" / "w.mcp.yaml"
    write(wrap_cfg, "name: w\nserver:\n  type: http\n  url: https://example.invalid/mcp\n")
    wrap_old = wrap_cfg.stat().st_mtime_ns - 10_000_000_000
    os.utime(wrap_cfg, ns=(wrap_old, wrap_old))
    os.utime(wrap_home / ".agent-mcp", ns=(wrap_old, wrap_old))
    wrap_start_ns = wrap_old + 2_000_000_000
    write(wrap_home / ".copilot-extensions" / "install-footprint", "new\n")
    write(
        wrap_home / ".copilot-extensions" / "footprint-migration" / "m1" / "journal.json",
        json.dumps({
            "schema": "copilot-extensions.footprint-migration-journal",
            "version": 1, "migrationId": "m1", "sequence": 1,
            "direction": "legacy-to-new", "state": "applied",
            "createdAt": "2099-01-01T00:00:00Z", "home": str(wrap_home), "entries": [],
        }),
    )
    wrap_env = {"HOME": str(wrap_home), "USERPROFILE": str(wrap_home)}
    wrap_proc = ProcessInfo(
        pid=35009, parent=1, exe=r"C:\Windows\System32\cmd.exe",
        cmdline=f'cmd.exe /d /s /c "agent-mcp bridge --config {wrap_cfg}"',
    )
    wrap_cache = hosted_mod.HostedSessionCache(
        ttl_seconds=5.0, monotonic=lambda: clock[0],
        context_reader=lambda _p: (wrap_env, wrap_start_ns),
    )
    journal_calls = 0
    original_read_journals = hosted_mod.read_journals

    def counting_journals(target_home: Path) -> list[dict[str, Any]]:
        nonlocal journal_calls
        journal_calls += 1
        return original_read_journals(target_home)

    monkeypatch.setattr(hosted_mod, "read_journals", counting_journals)
    for step in range(5):
        clock[0] = 400.0 + step * 0.5
        assert services.hosted_session(wrap_proc, home=wrap_home, cache=wrap_cache) is True
    assert journal_calls == 1

    # Unresolved target backs off instead of hitting context_reader on every 0.5s poll.
    env_calls = 0

    def counting_context(_p: ProcessInfo) -> tuple[dict[str, str], int]:
        nonlocal env_calls
        env_calls += 1
        return base_env, steady_start_ns

    backoff_cache = hosted_mod.HostedSessionCache(
        ttl_seconds=5.0, backoff_base=1.0, backoff_max=4.0,
        monotonic=lambda: clock[0], context_reader=counting_context,
    )
    clock[0] = 200.0
    assert services.hosted_session(missing_proc, home=home, cache=backoff_cache) is False
    assert env_calls == 1
    clock[0] = 200.5  # inside 1.0s backoff window -> skipped without re-reading env
    assert services.hosted_session(missing_proc, home=home, cache=backoff_cache) is False
    assert env_calls == 1
    clock[0] = 201.1  # backoff expired -> retried
    assert services.hosted_session(missing_proc, home=home, cache=backoff_cache) is False
    assert env_calls == 1  # env itself is still cached within TTL; verdict backoff doubled to 2.0s


def test_e36_live_process_environment_observation_reads_child_initial_environment(
    tmp_path: Path,
) -> None:
    """E36/E36b: read_process_context reads a live child's exec-time env, start time, and CWD."""
    import subprocess

    from worktree_manager import footprint_migration_hosted as hosted_mod

    if os.name != "nt" and not sys.platform.startswith("linux"):
        pytest.skip("native process environment reader is Windows/Linux only")
    child_cwd = tmp_path / "live-child-cwd"
    child_cwd.mkdir(parents=True, exist_ok=True)
    before_ns = time.time_ns() - 60_000_000_000
    child_env = {**os.environ, "AGENT_MCP_HOME_E36_TEST": "observed-live"}
    child = subprocess.Popen(
        [
            sys.executable, "-c",
            "import os, sys; sys.stdout.write(f'{os.getpid()}\\n'); sys.stdout.flush(); sys.stdin.read()",
        ],
        cwd=str(child_cwd),
        env=child_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        real_pid = int(child.stdout.readline().strip())
        ctx = hosted_mod.read_process_context(
            ProcessInfo(real_pid, child.pid if real_pid != child.pid else os.getpid(), sys.executable, "python"),
        )
        assert ctx is not None
        env, started_ns, observed_cwd = ctx
        assert env.get("AGENT_MCP_HOME_E36_TEST") == "observed-live"
        assert observed_cwd is not None
        assert observed_cwd.resolve() == child_cwd.resolve()
        after_ns = time.time_ns() + 60_000_000_000
        assert before_ns <= started_ns <= after_ns
    finally:
        if child.stdin is not None:
            child.stdin.close()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)


def test_e36b_relative_config_resolves_against_process_cwd_and_fails_closed(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E36b: relative --config paths resolve via verified process CWD with full fail-closed checks."""
    from _footprint_migration_fixtures import link_directory
    from worktree_manager import footprint_migration_hosted as hosted_mod

    dispatch_profile(home)
    mcp_root = home / ".agent-mcp"
    (mcp_root / "overrides").mkdir(parents=True, exist_ok=True)
    mcp_win_py = str(mcp_root / "versions" / "0.5.0-dev1" / ".venv" / "Scripts" / "python.exe")
    base_env = {"HOME": str(home), "USERPROFILE": str(home)}

    # Workspace A: realistic stateless .mcp.json config with http server + command auth + idle_timeout: 0.
    ws_stateless = home / "workspaces" / "repo-a"
    rel_cfg = ".ai/example/server.mcp.yaml"
    stateless_file = ws_stateless / ".ai" / "example" / "server.mcp.yaml"
    write(
        stateless_file,
        'server:\n  type: http\n  url: "https://example.invalid/mcp/"\n'
        'auth:\n  kind: command\n  command: ["${python}", "-I", "${config_dir}/../../tools/runner.py"]\n'
        "idle_timeout: 0\n",
    )

    # Workspace B: same relative path, but stateful FileBackend storage under ~/.agent-mcp/storage.
    ws_stateful = home / "workspaces" / "repo-b"
    write(
        ws_stateful / ".ai" / "example" / "server.mcp.yaml",
        'server:\n  type: http\n  url: "https://example.invalid/mcp/"\n'
        "decorators:\n  - type: storage\n",
    )

    # Workspace C: relative legacy .github/agents/demo.json shadowed by stateful canonical config.
    ws_canonical = home / "workspaces" / "repo-c"
    write(
        ws_canonical / ".github" / "agents" / "demo.json",
        '{"server": {"type": "http", "url": "https://example.invalid/mcp"}}\n',
    )
    write(
        ws_canonical / ".copilot-extensions" / "agent-mcp" / "agents" / "demo.json",
        '{"server": {"type": "http", "url": "https://example.invalid/mcp"}, '
        '"decorators": [{"type": "storage"}]}\n',
    )

    # Workspace D: linked CWD with '../sibling/server.mcp.yaml' — on Windows DOS lexical join
    # reads lexical_parent/sibling/server.mcp.yaml, while on POSIX kernel reads real_parent/sibling.
    real_parent = home / "real-tree"
    real_leaf = real_parent / "sub"
    real_leaf.mkdir(parents=True, exist_ok=True)
    lexical_parent = home / "lexical-tree"
    lexical_parent.mkdir(parents=True, exist_ok=True)
    stateful_body = (
        'server:\n  type: http\n  url: "https://example.invalid/mcp/"\n'
        "decorators:\n  - type: storage\n"
    )
    stateless_body = 'server:\n  type: http\n  url: "https://example.invalid/mcp/"\n'
    if os.name == "nt":
        # Windows Win32 opens lexical_parent/sibling (stateful) while real_parent/sibling is stateless.
        write(lexical_parent / "sibling" / "server.mcp.yaml", stateful_body)
        write(real_parent / "sibling" / "server.mcp.yaml", stateless_body)
    else:
        # POSIX kernel opens real_parent/sibling (stateful) while lexical_parent/sibling is stateless.
        write(real_parent / "sibling" / "server.mcp.yaml", stateful_body)
        write(lexical_parent / "sibling" / "server.mcp.yaml", stateless_body)
    linked_cwd = lexical_parent / "link-leaf"
    link_directory(linked_cwd, real_leaf)

    # Workspace E: direct bridge started inside .github/agents with basename '--config demo.json'
    # where the original file is stateful and its canonical sibling is stateless -> must fail closed.
    ws_basename = home / "workspaces" / "repo-basename"
    write(
        ws_basename / ".github" / "agents" / "demo.json",
        '{"server": {"type": "http", "url": "https://example.invalid/mcp"}, '
        '"decorators": [{"type": "storage"}]}\n',
    )
    write(
        ws_basename / ".copilot-extensions" / "agent-mcp" / "agents" / "demo.json",
        '{"server": {"type": "http", "url": "https://example.invalid/mcp"}}\n',
    )

    # Workspace F: symlinked/junctioned bridge directory whose realpath target has a stateful override
    # (works on both Windows via directory junction and POSIX via symlink).
    ws_fwd_link = home / "workspaces" / "repo-fwd-link"
    real_cfg_dir = home / "real-cfg-target"
    write(real_cfg_dir / "real-target.mcp.yaml", stateless_body)
    write(mcp_root / "overrides" / "real-target.yaml", "decorators:\n  - type: storage\n")
    link_directory(ws_fwd_link / ".ai", real_cfg_dir)

    # Workspace G: canonical-only migration — legacy .github/agents/demo.json is absent, while
    # canonical .copilot-extensions/agent-mcp/agents/demo.json is stateless -> MUST stay hosted.
    ws_canon_only = home / "workspaces" / "repo-canon-only"
    write(
        ws_canon_only / ".copilot-extensions" / "agent-mcp" / "agents" / "demo.json",
        '{"server": {"type": "http", "url": "https://example.invalid/mcp"}}\n',
    )

    steady_start_ns = time.time_ns() + 10_000_000_000
    pre_edit_start_ns = stateless_file.stat().st_mtime_ns - 10_000_000_000
    contexts: dict[int, hosted_mod.ProcessContext | None] = {
        36001: (base_env, steady_start_ns, ws_stateless),
        36002: (base_env, steady_start_ns, None),  # missing CWD -> fail closed
        36003: (base_env, steady_start_ns, home / "nonexistent-cwd"),  # non-dir CWD -> fail closed
        36004: (base_env, steady_start_ns, Path("relative/cwd")),  # relative CWD -> fail closed
        36005: (base_env, steady_start_ns, ws_stateful),  # FileBackend under migrated root -> fail closed
        36006: (base_env, pre_edit_start_ns, ws_stateless),  # modified after startup -> fail closed
        36007: (base_env, steady_start_ns, ws_canonical),  # canonical shadows legacy -> fail closed
        36008: (base_env, steady_start_ns, linked_cwd),  # '../sibling' resolves to stateful target -> fail closed
        36009: (base_env, steady_start_ns, ws_stateless),  # ~otheruser or drive/root-relative -> fail closed
        36019: (base_env, steady_start_ns, ws_basename / ".github" / "agents"),  # basename demo.json -> stateful
        36020: (base_env, steady_start_ns, ws_fwd_link),  # linked dir realpath override -> stateful
        36021: (base_env, steady_start_ns, ws_canon_only),  # canonical-only legacy spelling -> stateless
    }
    monkeypatch.setattr(hosted_mod, "read_process_context", lambda proc: contexts.get(proc.pid))

    stateless_proc = ProcessInfo(
        pid=36001, parent=1, exe=mcp_win_py,
        cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" "{rel_cfg}"',
    )
    stateful_same_rel = ProcessInfo(
        pid=36005, parent=1, exe=mcp_win_py,
        cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" "{rel_cfg}"',
    )

    # Shared HostedSessionCache isolates identical relative --config strings across distinct CWDs.
    shared_cache = hosted_mod.HostedSessionCache()
    assert services.hosted_session(stateless_proc, home=home, cache=shared_cache) is True
    assert services.classify(stateless_proc, home=home, cache=shared_cache)["class"] == "hosted-session"
    assert services.hosted_session(stateful_same_rel, home=home, cache=shared_cache) is False
    # Canonical-only bridge named via legacy .github/agents/demo.json spelling stays hosted.
    canon_only_proc = ProcessInfo(
        pid=36021, parent=1, exe=mcp_win_py,
        cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" ".github/agents/demo.json"',
    )
    assert services.hosted_session(canon_only_proc, home=home, cache=shared_cache) is True

    # Fail-closed negative cases.
    for pid, target in (
        (36002, rel_cfg),
        (36003, rel_cfg),
        (36004, rel_cfg),
        (36006, rel_cfg),
        (36007, ".github/agents/demo.json"),
        (36008, "../sibling/server.mcp.yaml"),
        (36009, "~otheruser/server.mcp.yaml"),
        (36009, r"\root-relative\server.mcp.yaml"),
        (36019, "demo.json"),
        (36020, ".ai/real-target.mcp.yaml"),
    ):
        proc = ProcessInfo(
            pid=pid, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" "{target}"',
        )
        assert services.hosted_session(proc, home=home) is False, (pid, target)
    if os.name == "nt":
        drive_rel = ProcessInfo(
            pid=36009, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" "C:relative\\server.mcp.yaml"',
        )
        assert services.hosted_session(drive_rel, home=home) is False

    # End-to-end apply succeeds with a native Windows uv venv trampoline parent (backed by
    # pyvenv.cfg, whose CWD moved to %TEMP%) plus its real base-Python child (CWD = ws_stateless),
    # while a stateful Python bridge parent spawning a stateless child bridge with a different
    # AGENT_MCP_HOME stays HELD in drain.
    write(mcp_root / "versions" / "0.5.0-dev1" / ".venv" / "pyvenv.cfg", "home = C:\\Python312\n")
    temp_cwd = home / "trampoline-temp"
    temp_cwd.mkdir(parents=True, exist_ok=True)
    trampoline_parent = ProcessInfo(
        pid=36010, parent=1, exe=mcp_win_py, started=100,
        cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" "{rel_cfg}"',
    )
    real_child = ProcessInfo(
        pid=36011, parent=36010, exe=str(home / "uv-python" / "python.exe"), started=105,
        cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" "{rel_cfg}"',
    )
    stateful_trampoline = ProcessInfo(
        pid=36012, parent=1, exe=mcp_win_py, started=100,
        cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" "{rel_cfg}"',
    )
    stateful_child = ProcessInfo(
        pid=36013, parent=36012, exe=str(home / "uv-python" / "python.exe"), started=105,
        cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" "{rel_cfg}"',
    )
    # Stateful real Python parent (override enables storage via AGENT_MCP_HOME) launching a
    # stateless child bridge with the same target under a different AGENT_MCP_HOME: parent stays HELD!
    stateful_parent_home = mcp_root / "parent-tenant"
    write(stateful_parent_home / "overrides" / "server.yaml", "decorators:\n  - type: storage\n")
    stateful_parent_bridge = ProcessInfo(
        pid=36014, parent=1, exe=str(home / "uv-python" / "python.exe"), started=100,
        cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" "{rel_cfg}"',
    )
    stateless_nested_child = ProcessInfo(
        pid=36015, parent=36014, exe=str(home / "uv-python" / "python.exe"), started=105,
        cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" "{rel_cfg}"',
    )
    contexts[36010] = (base_env, steady_start_ns, temp_cwd)
    contexts[36011] = (base_env, steady_start_ns, ws_stateless)
    contexts[36012] = (base_env, steady_start_ns, temp_cwd)
    contexts[36013] = (base_env, steady_start_ns, ws_stateful)
    contexts[36014] = ({**base_env, "AGENT_MCP_HOME": str(stateful_parent_home)}, steady_start_ns, ws_stateless)
    contexts[36015] = (base_env, steady_start_ns, ws_stateless)

    from worktree_manager import footprint_migration_processes as processes

    tramp_census = processes.census(
        [mcp_root],
        enumerator=lambda: [
            trampoline_parent, real_child,
            stateful_trampoline, stateful_child,
            stateful_parent_bridge, stateless_nested_child,
        ],
        self_pid=99999,
        hosted=hosted_mod.HostedSessionCache().matcher(home, [mcp_root]),
    )
    tramp_excluded = {proc.pid: reason for reason, proc in tramp_census.excluded}
    assert tramp_excluded[36011] == "hosted-session"
    assert tramp_excluded[36010] == "hosted-session"
    assert tramp_excluded[36015] == "hosted-session"
    assert {proc.pid for proc in tramp_census.holders} == {36012, 36013, 36014}

    # On POSIX, intermediate symlinks before '..' (link/../server.mcp.yaml where link -> elsewhere/sub)
    # resolve via elsewhere/server.mcp.yaml (matching kernel open()), not lexical cwd/server.mcp.yaml.
    if os.name != "nt":
        posix_ws = home / "workspaces" / "posix-link-ws"
        posix_elsewhere = home / "posix-elsewhere"
        (posix_elsewhere / "sub").mkdir(parents=True, exist_ok=True)
        write(
            posix_ws / "server.mcp.yaml",
            'server:\n  type: http\n  url: "https://example.invalid/mcp/"\n',
        )
        write(
            posix_elsewhere / "server.mcp.yaml",
            'server:\n  type: http\n  url: "https://example.invalid/mcp/"\n'
            "decorators:\n  - type: storage\n",
        )
        link_directory(posix_ws / "link", posix_elsewhere / "sub")
        contexts[36016] = (base_env, steady_start_ns, posix_ws)
        posix_link_proc = ProcessInfo(
            pid=36016, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" "link/../server.mcp.yaml"',
        )
        assert services.hosted_session(posix_link_proc, home=home) is False

        # POSIX symlinked .github/agents/demo.json -> stateless external file, while canonical
        # sibling .copilot-extensions/agent-mcp/agents/demo.json enables storage (direct path).
        sym_ws = home / "workspaces" / "posix-sym-agent"
        ext_stateless = home / "posix-ext-shared.json"
        write(ext_stateless, '{"server": {"type": "http", "url": "https://example.invalid/mcp"}}\n')
        (sym_ws / ".github" / "agents").mkdir(parents=True, exist_ok=True)
        os.symlink(ext_stateless, sym_ws / ".github" / "agents" / "demo.json")
        write(
            sym_ws / ".copilot-extensions" / "agent-mcp" / "agents" / "demo.json",
            '{"server": {"type": "http", "url": "https://example.invalid/mcp"}, '
            '"decorators": [{"type": "storage"}]}\n',
        )
        contexts[36017] = (base_env, steady_start_ns, sym_ws)
        sym_direct_proc = ProcessInfo(
            pid=36017, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" ".github/agents/demo.json"',
        )
        assert services.hosted_session(sym_direct_proc, home=home) is False

        # POSIX symlinked bridge whose realpath target has a stateful override (forwarded path).
        fwd_ws = home / "workspaces" / "posix-fwd-sym"
        fwd_target = home / "posix-fwd-real.mcp.yaml"
        write(fwd_target, 'server:\n  type: http\n  url: "https://example.invalid/mcp/"\n')
        write(mcp_root / "overrides" / "posix-fwd-real.yaml", "decorators:\n  - type: storage\n")
        (fwd_ws / ".ai").mkdir(parents=True, exist_ok=True)
        os.symlink(fwd_target, fwd_ws / ".ai" / "alias.mcp.yaml")
        contexts[36018] = (base_env, steady_start_ns, fwd_ws)
        sym_fwd_proc = ProcessInfo(
            pid=36018, parent=1, exe=mcp_win_py,
            cmdline=f'"{mcp_win_py}" -m agent_mcp "bridge" "--config" ".ai/alias.mcp.yaml"',
        )
        assert services.hosted_session(sym_fwd_proc, home=home) is False

    ok_world = World(home)
    ok_world.running["live-rel-trampoline"] = trampoline_parent
    ok_world.running["live-rel-mcp"] = real_child
    applied = run(
        migration.apply, home,
        ok_world.steps(FakeFootprints(home, DISPATCH)),
        enumerator=ok_world.enumerate,
    )
    assert applied["outcome"] == "applied", applied
    assert {"live-rel-trampoline", "live-rel-mcp"} <= set(ok_world.running)

    # Rollback to legacy first isn't needed: test stateful block in an isolated fresh home.
    blocked_home = home / "blocked-rel-home"
    dispatch_profile(blocked_home)
    (blocked_home / ".agent-mcp" / "overrides").mkdir(parents=True, exist_ok=True)
    blocked_py = str(blocked_home / ".agent-mcp" / "versions" / "0.5.0-dev1" / ".venv" / "Scripts" / "python.exe")
    blocked_proc = ProcessInfo(
        pid=36005, parent=1, exe=blocked_py,
        cmdline=f'"{blocked_py}" -m agent_mcp "bridge" "--config" "{rel_cfg}"',
    )
    blocked_world = World(blocked_home)
    blocked_world.running["stateful-rel-mcp"] = blocked_proc
    blocked = run(
        migration.apply, blocked_home,
        blocked_world.steps(FakeFootprints(blocked_home, DISPATCH)),
        enumerator=blocked_world.enumerate,
    )
    assert blocked["outcome"] == "stopped-before-copy", blocked


def test_e36b_windows_peb_cwd_and_linux_proc_cwd_parsing(tmp_path: Path) -> None:
    """E36b: unit-test Windows PEB CurrentDirectory.DosPath decoding and Linux /proc/<pid>/cwd."""
    from worktree_manager import footprint_migration_process_env as proc_env

    # Windows PEB CurrentDirectory.DosPath UTF-16LE decoding.
    def _enc(text: str) -> bytes:
        return text.encode("utf-16-le")

    normal = _enc("C:\\work\\repo\\")
    assert proc_env._decode_windows_cwd(normal, length=len(normal), maximum=520) == "C:\\work\\repo"
    drive_root = _enc("C:\\")
    assert proc_env._decode_windows_cwd(drive_root, length=len(drive_root), maximum=16) == "C:\\"
    ext_drive = _enc("\\\\?\\C:\\work\\repo\\")
    assert proc_env._decode_windows_cwd(ext_drive, length=len(ext_drive), maximum=520) == "C:\\work\\repo"
    ext_unc = _enc("\\\\?\\UNC\\srv\\share\\dir\\")
    assert proc_env._decode_windows_cwd(ext_unc, length=len(ext_unc), maximum=520) == "\\\\srv\\share\\dir"

    # Malformed / bounded / non-absolute Windows PEB CWD cases must return None.
    assert proc_env._decode_windows_cwd(b"", length=0, maximum=16) is None
    assert proc_env._decode_windows_cwd(normal, length=len(normal) - 1, maximum=520) is None  # odd length
    assert proc_env._decode_windows_cwd(normal, length=len(normal), maximum=len(normal) - 2) is None  # len > max
    assert proc_env._decode_windows_cwd(normal, length=65538, maximum=65540) is None  # > _MAX_CWD_BYTES
    assert proc_env._decode_windows_cwd(b"\x00\xd8", length=2, maximum=4) is None  # invalid UTF-16 surrogate
    nul_embedded = _enc("C:\\work\x00\\repo")
    assert proc_env._decode_windows_cwd(nul_embedded, length=len(nul_embedded), maximum=64) is None
    for bad in ("relative\\dir", "C:drive-relative", "\\root-relative"):
        raw = _enc(bad)
        assert proc_env._decode_windows_cwd(raw, length=len(raw), maximum=64) is None, bad

    # Linux /proc/<pid> stat + environ + cwd observation (including deleted CWD and PID-reuse guard).
    proc_root = tmp_path / "proc"
    pid_dir = proc_root / "4242"
    pid_dir.mkdir(parents=True)
    (proc_root / "stat").write_text("cpu 0 0 0 0\nbtime 1700000000\n", encoding="utf-8")
    # stat fields after "(comm) ": state(0) ppid(1) ... starttime(19)
    fields = ["S", "1"] + ["0"] * 17 + ["500", "0"]
    (pid_dir / "stat").write_text(f"4242 (python) {' '.join(fields)}\n", encoding="utf-8")
    (pid_dir / "environ").write_bytes(b"HOME=/home/example\0AGENT_MCP_HOME=/home/example/.agent-mcp\0")

    ctx = proc_env._read_linux_process_context(
        4242, expected_start=500, proc_root=proc_root, ticks_per_second=100,
        readlink=lambda _p: "/home/example/repo",
    )
    assert ctx is not None
    env, start_ns, cwd = ctx
    assert env == {"HOME": "/home/example", "AGENT_MCP_HOME": "/home/example/.agent-mcp"}
    assert start_ns == (1700000000 * 100 + 500) * 10_000_000
    assert cwd == Path("/home/example/repo")

    # Deleted or relative /proc/<pid>/cwd yields cwd=None without discarding valid env/start_ns.
    for bad_link in ("/home/example/repo (deleted)", "relative/path", ""):
        def _return_bad(_p: Path, _val: str = bad_link) -> str:
            return _val

        ctx_bad = proc_env._read_linux_process_context(
            4242, expected_start=500, proc_root=proc_root, ticks_per_second=100,
            readlink=_return_bad,
        )
        assert ctx_bad is not None and ctx_bad[2] is None, bad_link

    # Unreadable cwd symlink yields cwd=None while keeping env/start_ns.
    def _raise_oserror(_p: Path) -> str:
        raise PermissionError("denied")

    ctx_perm = proc_env._read_linux_process_context(
        4242, expected_start=500, proc_root=proc_root, ticks_per_second=100,
        readlink=_raise_oserror,
    )
    assert ctx_perm is not None and ctx_perm[2] is None

    # PID reuse between initial stat read and post-read verification fails closed (returns None).
    def _mutate_stat_on_readlink(_p: Path) -> str:
        mutated = ["S", "1"] + ["0"] * 17 + ["999", "0"]
        (pid_dir / "stat").write_text(f"4242 (python) {' '.join(mutated)}\n", encoding="utf-8")
        return "/home/example/repo"

    assert proc_env._read_linux_process_context(
        4242, expected_start=500, proc_root=proc_root, ticks_per_second=100,
        readlink=_mutate_stat_on_readlink,
    ) is None


def test_keep_refuses_service_restart_after_callback_failure_despite_published_markers_and_launchers(
    home: Path,
) -> None:
    """Publication before a failed start callback must never qualify keep() to start services."""
    dispatch_profile(home)
    install_launcher(home, "agent-vault", "legacy agent-vault\n")
    world = World(home)
    world.start("agent-dispatch", "legacy")

    class CallbackFailedFootprints(FakeFootprints):
        def install(
            self, footprint: Path, apps_root: Path, names: tuple[str, ...], *, stage: bool,
            deadline: float, log: Path | None = None,
        ) -> None:
            # Write every current-version marker and incoming launcher (simulating
            # runtime_application_install.py publishing before running start), then
            # raise as if agent-vault's start callback failed with ApplicationStartupUncertain.
            super().install(footprint, apps_root, names, stage=stage, deadline=deadline, log=log)
            if not stage:
                raise subprocess.CalledProcessError(3, ["agent-vault", "__source-start"])

    footprints = CallbackFailedFootprints(home, DISPATCH)
    steps = world.steps(footprints)
    # Force unswitch to fail so the migration must keep the incoming selector and invoke keep().
    def fail_unswitch(context: migration.Context) -> dict[str, Any]:
        del context
        raise receivers.StepFailed(["incoming writer still running"], {})

    steps.unswitch = fail_unswitch  # type: ignore[method-assign]
    result = run(migration.apply, home, steps, enumerator=world.enumerate)
    assert result["outcome"] == "failed", result
    assert (home / ".copilot-extensions" / "install-footprint").read_text(encoding="utf-8").strip() == "new"
    keep_step = next(step for step in result["steps"] if step["step"] == "keep")
    assert "activation-incomplete" in str(keep_step), keep_step
    assert keep_step.get("result", {}).get("started") == []
    # No incoming service start verb may have been invoked on the unqualified keep().
    assert not any(side == "new" and verb[-1] in ("_ensure-coordinator", "start") for _app, verb, side in world.verbs)


def test_stopped_vault_without_config_root_skips_missing_context_exit_3_and_untracks(
    home: Path,
) -> None:
    """A stopped systemd/daemon vault without --configuration-root skips exit 3 missing-context cleanly."""
    dispatch_profile(home)
    install_launcher(home, "agent-vault", "legacy agent-vault\n")
    footprints = FakeFootprints(home, DISPATCH)
    world = World(home)
    world.start("agent-vault", "legacy")
    steps = world.steps(footprints)
    real_runner = steps.runner

    def missing_context_start(argv: Any, env: Any, timeout: float, log: Path) -> int:
        if any("agent-vault" in str(part) for part in argv) and argv[-1] == "start":
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a", encoding="utf-8") as handle:
                handle.write(
                    "Error: Agent Vault repository context is missing. "
                    "Run from an adopted repository or use '<repo> vault unlock' from any directory.\n"
                )
            return 3
        return real_runner(argv, env, timeout, log)

    steps.runner = missing_context_start
    applied = run(migration.apply, home, steps, enumerator=world.enumerate)
    assert applied["outcome"] == "applied", applied
    switch_step = next(step for step in applied["steps"] if step["step"] == "switch")
    assert any("repository context unavailable" in note for note in switch_step["result"].get("notes", []))
    assert "agent-vault" not in steps.started


def test_bridge_daemon_classifier_handles_posix_console_script_and_rejects_non_daemons(
    home: Path,
) -> None:
    """POSIX /bin/agent-bridge start classifies as bridge-daemon; helpers/carriers/wrappers do not."""
    posix_console = ProcessInfo(
        pid=375, parent=1,
        exe="/home/user/.local/share/uv/python/cpython-3.10.20-linux-aarch64-gnu/bin/python3.10",
        cmdline="/home/user/.agent-bridge/versions/0.9.93-dev1/bin/python "
                "/home/user/.agent-bridge/versions/0.9.93-dev1/bin/agent-bridge start",
        argv=(
            "/home/user/.agent-bridge/versions/0.9.93-dev1/bin/python",
            "/home/user/.agent-bridge/versions/0.9.93-dev1/bin/agent-bridge",
            "start",
        ),
    )
    module_start = ProcessInfo(
        pid=376, parent=1, exe="/usr/bin/python3",
        cmdline="/usr/bin/python3 -m agent_bridge start",
    )
    main_source_start = ProcessInfo(
        pid=377, parent=1, exe="/usr/bin/python3",
        cmdline="/usr/bin/python3 /home/user/.agent-bridge/src/agent_bridge/__main__.py __source-start",
    )
    inline_start = ProcessInfo(
        pid=378, parent=1, exe="C:\\uv\\python.exe",
        cmdline='C:\\uv\\python.exe -c "import runpy; runpy.run_module(\'agent_bridge\')" start',
    )
    helper_proc = ProcessInfo(
        pid=379, parent=1, exe="/usr/bin/python3",
        cmdline="/usr/bin/python3 /home/user/.local/bin/agent-bridge-helper start",
    )
    wrapper_proc = ProcessInfo(
        pid=380, parent=1, exe="/usr/bin/python3",
        cmdline="/usr/bin/python3 /usr/local/bin/other-tool --note agent-bridge start",
    )
    carrier_proc = ProcessInfo(
        pid=381, parent=1, exe="/usr/bin/python3",
        cmdline="/usr/bin/python3 -m agent_bridge carrier --stdio",
    )
    for daemon in (posix_console, module_start, main_source_start, inline_start):
        assert services.classify(daemon, home=home)["class"] == "bridge-daemon", daemon
    assert services.classify(helper_proc, home=home)["class"] == "unclassified"
    assert services.classify(wrapper_proc, home=home)["class"] == "unclassified"
    assert services.classify(carrier_proc, home=home)["class"] == "bridge-carrier"

