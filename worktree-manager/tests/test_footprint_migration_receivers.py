"""footprint migrate's real receivers: stage, quiesce, switch, undo and rollback.

Every test runs in an isolated HOME with a fake footprint producer, a recorded
lifecycle runner and a fake process table, so no real launcher, service or
process is touched.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import zipfile
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from _footprint_migration_fixtures import (
    isolate_home,
    journal,
    legacy_profile,
    rows,
    run,
    selector,
    tree,
    write,
)

from worktree_manager import application_footprints
from worktree_manager import footprint_follow as follow
from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_detach as detaching
from worktree_manager import footprint_migration_lifecycle as lifecycle
from worktree_manager import footprint_migration_processes as processes
from worktree_manager import footprint_migration_receivers as receivers
from worktree_manager import footprint_migration_services as services
from worktree_manager import footprint_migration_state as states
from worktree_manager import mux_footprint_handoff
from worktree_manager.footprint_migration_processes import ProcessInfo


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return isolate_home(tmp_path, monkeypatch)


def launcher_name(command: str) -> str:
    return f"{command}.cmd" if os.name == "nt" else command


def install_launcher(home: Path, command: str, text: str) -> Path:
    return write(services.bin_dir(home) / launcher_name(command), text)


class FakeFootprints:
    """A footprint producer whose setup writes slots, selections and launchers."""

    def __init__(
        self, home: Path, apps: Mapping[str, tuple[str, tuple[str, ...]]], *,
        dependencies: Mapping[str, tuple[str, ...]] | None = None,
        unactivated: tuple[str, ...] = (),
    ) -> None:
        self.home = home
        self.apps = dict(apps)
        self.dependencies = dict(dependencies or {})
        self.unactivated = unactivated
        self.calls: list[tuple[Any, ...]] = []
        self.logs: list[Path | None] = []

    def preflight(self, home: Path, prepared: bool) -> list[dict[str, Any]]:
        self.calls.append(("preflight", prepared))
        return []

    def produce(
        self, home: Path, output: Path, deadline: float, *,
        running_apps: Sequence[str] = (),
    ) -> Path:
        self.calls.append(("produce", output))
        output.mkdir(parents=True, exist_ok=True)
        return output

    def plan(
        self, footprint: Path, apps_root: Path, selected: tuple[str, ...],
    ) -> list[receivers.AppPlan]:
        names = set(selected or self.apps)
        for name in list(names):
            names.update(self.dependencies.get(name, ()))
        return [
            receivers.AppPlan(name, *self.apps.get(name, ("1.0", ())))
            for name in sorted(names)
        ]

    def install(
        self, footprint: Path, apps_root: Path, names: tuple[str, ...], *, stage: bool,
        deadline: float, log: Path | None = None,
    ) -> None:
        self.calls.append(("install", names, stage))
        self.logs.append(log)
        for name in names:
            version, commands = self.apps[name]
            write(apps_root / name / "versions" / version / "application.json", "{}\n")
            if stage or name in self.unactivated:
                continue
            write(apps_root / name / "current-version", f"{version}\n")
            # Installer scaffolding activation regenerates with this root's paths.
            write(apps_root / name / "payload-dir", f"new payload {name}\n")
            for command in commands:
                install_launcher(self.home, command, f"new {name}\n")
                write(services.bin_dir(self.home) / f"{command}.sh", f"new {name} sh\n")


class World:
    """A process table the recorded lifecycle verbs start and stop."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.running: dict[str, ProcessInfo] = {}
        self.verbs: list[tuple[str, tuple[str, ...], str]] = []
        # Exit codes returned after the verb acted, and failures that act on nothing.
        self.codes: dict[tuple[str, str], int] = {}
        self.failures: dict[tuple[str, str], int] = {}
        # Failures that act on nothing the first time only.
        self.once: dict[tuple[str, str], int] = {}
        # (app, launcher side) whose stop succeeds while the process outlives it for
        # this many process scans, as a server that acknowledges shutdown before exiting.
        self.lingering: dict[tuple[str, str], int] = {}
        self._exiting: dict[str, int] = {}
        self.environments: list[Mapping[str, str]] = []
        self.retired: list[Path] = []
        self.outcomes: list[str] = []
        self.monitor_method = "shutdown"
        self.monitored: list[tuple[list[Path], list[int]]] = []
        self._next = 70000
        self.python = str(home.parent / "uv" / "python" / "python.exe")
        # Global options the vault service ran with, and those each verb carried.
        self.vault_options = "--foreground --persistent"
        self.options: list[tuple[str, tuple[str, ...]]] = []

    def root(self, app: str, side: str) -> Path:
        if side == "new":
            return self.home / ".copilot-extensions" / "apps" / app
        return self.home / f".{app}"

    def start(self, app: str, side: str) -> None:
        self._next += 1
        root = self.root(app, side)
        if app == "agent-vault":
            cmdline = (
                f'"{self.python}" -B -c "import runpy;runpy.run_module(\'agent_vault.service\')" '
                f"{root / 'versions' / '0.2.0' / 'Lib' / 'site-packages'} {self.vault_options}"
            )
            exe = self.python
        elif app == "worktree-manager":
            exe = str(root / "versions" / "1.0" / "Scripts" / "python.exe")
            cmdline = f'"{exe}" -m worktree_manager mux-daemon run'
        elif app == "agent-worktrees":
            exe = self.python
            launcher = root / "versions" / "1.0" / ".runtime-bootstrap" / "runtime_launcher.py"
            cmdline = (
                f'"{self.python}" -I -S -B {launcher} -m agent_worktrees status-monitor '
                "--passive --control-port 1"
            )
        else:
            exe = self.python
            cmdline = (
                f'"{self.python}" -X agent_dispatch_install_dir={root} -m agent_dispatch serve '
                "--host 127.0.0.1 --port 1 --passive"
            )
        self.running[app] = ProcessInfo(self._next, None, exe, cmdline)

    def side(self, app: str) -> str | None:
        process = self.running.get(app)
        if process is None:
            return None
        return "new" if ".copilot-extensions" in (process.cmdline or "") else "legacy"

    def enumerate(self) -> list[ProcessInfo]:
        found = list(self.running.values())
        for app in list(self._exiting):
            self._exiting[app] -= 1
            if self._exiting[app] <= 0:
                del self._exiting[app]
                self.running.pop(app, None)
        return found

    def runner(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float, log: Path,
    ) -> int:
        bin_dir = services.bin_dir(self.home)
        index = next(i for i, arg in enumerate(argv) if Path(arg).parent == bin_dir)
        path = Path(argv[index])
        app = path.name.split(".")[0]
        verb = tuple(argv[index + 1:])
        options: tuple[str, ...] = ()
        if verb[:1] == ("--configuration-root",):
            options, verb = verb[:2], verb[2:]
        self.options.append((app, options))
        side = path.read_text(encoding="utf-8").split()[0]
        self.verbs.append((app, verb, side))
        self.environments.append(dict(env))
        key = (app, " ".join(verb))
        if key in self.once:
            return self.once.pop(key)
        if key in self.failures:
            return self.failures[key]
        if app in [service.app for service in services.SERVICES]:
            if verb == services.service(app).stop:
                if (app, side) in self.lingering:
                    self._exiting[app] = self.lingering[(app, side)]
                else:
                    self.running.pop(app, None)
            elif verb == services.service(app).start:
                self.start(app, side)
        return self.codes.get(key, 0)

    def retire(self, root: Path) -> dict[str, Any]:
        # The real guard: in this isolated profile no daemon routes, so a hand-off made
        # under its footprint's selection finds no other daemon, and one made under the
        # other footprint's selection is refused as not-selected.
        self.retired.append(root)
        outcome = mux_footprint_handoff.retire_outgoing(root)
        self.outcomes.append(outcome["outcome"])
        return outcome

    def monitor(
        self, roots: Sequence[Path], holders: Sequence[ProcessInfo], grace: float,
    ) -> list[dict[str, Any]]:
        # The status monitor's control-surface retirement; ``monitor_method`` names
        # how it ends: "shutdown" exits, anything else leaves it running.
        self.monitored.append(([*roots], [process.pid for process in holders]))
        records = []
        for process in holders:
            exited = self.monitor_method == "shutdown"
            if exited:
                self.running = {
                    app: found for app, found in self.running.items() if found.pid != process.pid
                }
            records.append({"pid": process.pid, "method": self.monitor_method, "exited": exited})
        return records

    def steps(
        self, footprints: FakeFootprints, footprint: Path | None = None,
    ) -> receivers.ReceiverSteps:
        return receivers.ReceiverSteps(
            footprint=footprint, footprints=footprints, runner=self.runner, retire=self.retire,
            monitor=self.monitor,
        )


def dispatch_profile(home: Path) -> None:
    legacy_profile(home)
    install_launcher(home, "agent-dispatch", "legacy agent-dispatch\n")
    write(home / ".agent-dispatch" / "payload-dir", "legacy payload\n")
    write(home / ".agent-dispatch" / "resolve-runtime.ps1", "# legacy scaffolding\n")
    write(home / ".agent-dispatch" / "data" / "snapshots" / "keep.json", "{}\n")


DISPATCH = {"agent-dispatch": ("0.2.0", ("agent-dispatch",))}


def test_round_trip_stops_starts_and_restores_launchers(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_profile(home)
    monkeypatch.setenv("AGENT_DISPATCH_ROOT", str(home / ".agent-dispatch"))
    # Installation-bound callers also pin the legacy routing and run directories.
    monkeypatch.setenv("AGENT_DISPATCH_ROUTING_DIR", str(home / ".agent-dispatch"))
    monkeypatch.setenv("AGENT_DISPATCH_RUN_DIR", str(home / ".agent-dispatch" / "run"))
    legacy_bin = tree(services.bin_dir(home))
    apps = home / ".copilot-extensions" / "apps"
    world = World(home)
    world.start("agent-dispatch", "legacy")
    footprints = FakeFootprints(home, DISPATCH)

    applied = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert applied["outcome"] == "applied", applied
    assert [call for call in footprints.calls if call[0] != "preflight"] == [
        ("produce", states.migration_dir(home, applied["migrationId"])
         / "footprint-source"),
        ("install", ("agent-dispatch",), True), ("install", ("agent-dispatch",), False),
    ]
    assert world.verbs == [
        ("agent-dispatch", ("_stop-coordinator",), "legacy"),
        ("agent-dispatch", ("_ensure-coordinator",), "new"),
    ]
    assert all("AGENT_DISPATCH_ROOT" not in env for env in world.environments)
    pinned = ("AGENT_DISPATCH_ROUTING_DIR", "AGENT_DISPATCH_RUN_DIR")
    assert world.environments and all(
        name not in env for env in world.environments for name in pinned
    )
    assert world.side("agent-dispatch") == "new"
    assert selector(home) == "new\n"
    assert rows(apps / "agent-dispatch" / "tasks.sqlite3") == ["first"]
    # Root scaffolding is regenerated by activation, never carried across.
    assert not (apps / "agent-dispatch" / "resolve-runtime.ps1").exists()
    assert (apps / "agent-dispatch" / "payload-dir").read_text(encoding="utf-8") == (
        "new payload agent-dispatch\n"
    )
    assert (apps / "agent-dispatch" / "data" / "snapshots" / "keep.json").is_file()
    quiesced = next(step["result"] for step in applied["steps"] if step["step"] == "quiesce")
    assert quiesced["stopped"] == ["agent-dispatch"]
    assert [holder["class"] for holder in applied["receivers"]] == ["service"]

    write(apps / "agent-dispatch" / "config.yaml", "mode: soak\n")
    world.verbs.clear()
    rolled = run(migration.rollback, home, world.steps(footprints), enumerator=world.enumerate)

    assert rolled["outcome"] == "rolled-back", rolled
    assert world.verbs == [
        ("agent-dispatch", ("_stop-coordinator",), "new"),
        ("agent-dispatch", ("_ensure-coordinator",), "legacy"),
    ]
    assert world.side("agent-dispatch") == "legacy"
    assert selector(home) == "legacy\n"
    # The legacy launchers are back exactly, including removing the extra variant.
    assert tree(services.bin_dir(home)) == legacy_bin
    assert (home / ".agent-dispatch" / "config.yaml").read_text(encoding="utf-8") == (
        "mode: soak\n"
    )
    assert (home / ".agent-dispatch" / "payload-dir").read_text(encoding="utf-8") == (
        "legacy payload\n"
    )
    switched = next(step["result"] for step in rolled["steps"] if step["step"] == "switch")
    assert switched["manager"] == {"status": "no-manager-daemon"}
    assert switched["launchers"]["removed"] == ["agent-dispatch.sh"]

    world.verbs.clear()
    again = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert again["outcome"] == "applied", again
    assert world.side("agent-dispatch") == "new"
    assert (apps / "agent-dispatch" / "config.yaml").read_text(encoding="utf-8") == "mode: soak\n"


def test_quiesce_stops_in_reverse_order_and_accepts_a_stopped_vault(home: Path) -> None:
    dispatch_profile(home)
    write(home / ".agent-vault" / "current-version", "0.2.0\n")
    write(home / ".agent-vault" / "config.json", "{}\n")
    install_launcher(home, "agent-vault", "legacy agent-vault\n")
    world = World(home)
    world.start("agent-vault", "legacy")
    world.start("agent-dispatch", "legacy")
    world.codes[("agent-vault", "stop")] = 1
    footprints = FakeFootprints(home, {**DISPATCH, "agent-vault": ("0.2.0", ("agent-vault",))})

    applied = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert applied["outcome"] == "applied", applied
    assert [(app, verb) for app, verb, _side in world.verbs] == [
        ("agent-dispatch", ("_stop-coordinator",)), ("agent-vault", ("stop",)),
        ("agent-vault", ("start",)), ("agent-dispatch", ("_ensure-coordinator",)),
    ]
    switched = next(step["result"] for step in applied["steps"] if step["step"] == "switch")
    assert switched["started"] == ["agent-vault", "agent-dispatch"]
    assert any("agent-vault unlock" in note for note in switched["notes"])


MONITORED = {**DISPATCH, "agent-worktrees": ("1.0", ("agent-worktrees",))}


def monitor_profile(home: Path) -> World:
    dispatch_profile(home)
    write(home / ".agent-worktrees" / "current-version", "1.0\n")
    install_launcher(home, "agent-worktrees", "legacy agent-worktrees %~dp0agent-worktrees.ps1 AW_FENCED\n")
    world = World(home)
    world.start("agent-worktrees", "legacy")
    world.start("agent-dispatch", "legacy")
    return world


def test_quiesce_retires_the_status_monitor_and_switch_restarts_the_selected_one(
    home: Path,
) -> None:
    world = monitor_profile(home)
    monitor = world.running["agent-worktrees"].pid
    footprints = FakeFootprints(home, MONITORED)

    applied = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert applied["outcome"] == "applied", applied
    assert world.monitored == [([
        home / ".agent-worktrees", home / ".copilot-extensions" / "apps" / "agent-worktrees",
    ], [monitor])]
    assert world.verbs == [
        ("agent-dispatch", ("_stop-coordinator",), "legacy"),
        ("agent-dispatch", ("_ensure-coordinator",), "new"),
        ("agent-worktrees", ("status-monitor-restart",), "new"),
    ]
    assert world.side("agent-worktrees") == "new"
    quiesced = next(step["result"] for step in applied["steps"] if step["step"] == "quiesce")
    assert quiesced["stopped"] == ["agent-worktrees", "agent-dispatch"]
    assert quiesced["retired"] == [{"pid": monitor, "method": "shutdown", "exited": True}]
    assert quiesced["waitingFor"] == []


@pytest.mark.parametrize("method", ["terminated", "identity-mismatch"])
def test_a_status_monitor_that_outlives_retirement_stops_the_migration_before_copy(
    home: Path, method: str,
) -> None:
    # A refused termination, or a PID that now names another process, leaves the
    # holder unretired: the migration stops rather than copy under a live writer.
    world = monitor_profile(home)
    world.monitor_method = method
    footprints = FakeFootprints(home, MONITORED)

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    assert "agent-worktrees did not retire" in result["error"]
    # The monitor was retired first, so nothing else stopped; resume restarts the rest.
    assert ("agent-dispatch", ("_stop-coordinator",), "legacy") not in world.verbs
    assert world.side("agent-dispatch") == "legacy"
    assert migration.read_selector(home) == "legacy"
    assert not (home / ".copilot-extensions" / "apps" / "agent-dispatch" / "config.yaml").exists()


def test_an_unidentifiable_status_monitor_is_left_for_the_drain(home: Path) -> None:
    world = monitor_profile(home)
    world.monitor_method = "identity-unavailable"
    monitor = world.running["agent-worktrees"].pid
    footprints = FakeFootprints(home, MONITORED)

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "stopped-before-copy", result
    quiesced = next(step["result"] for step in result["steps"] if step["step"] == "quiesce")
    assert [holder["pid"] for holder in quiesced["waitingFor"]] == [monitor]
    assert [holder["pid"] for holder in result["holders"]] == [monitor]
    assert migration.read_selector(home) == "legacy"
    assert world.side("agent-dispatch") == "legacy"


def test_a_failed_stop_restarts_what_quiesce_stopped_and_copies_nothing(home: Path) -> None:
    dispatch_profile(home)
    write(home / ".agent-vault" / "current-version", "0.2.0\n")
    install_launcher(home, "agent-vault", "legacy agent-vault\n")
    world = World(home)
    world.start("agent-vault", "legacy")
    world.start("agent-dispatch", "legacy")
    world.failures[("agent-vault", "stop")] = 3
    footprints = FakeFootprints(home, {**DISPATCH, "agent-vault": ("0.2.0", ("agent-vault",))})

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    assert "agent-vault stop exited 3" in result["error"]
    assert [(app, verb, side) for app, verb, side in world.verbs[2:]] == [
        ("agent-vault", ("start",), "legacy"), ("agent-dispatch", ("_ensure-coordinator",), "legacy"),
    ]
    assert world.side("agent-dispatch") == "legacy"
    assert migration.read_selector(home) == "legacy"
    assert not (home / ".copilot-extensions" / "apps" / "agent-dispatch" / "config.yaml").exists()


@pytest.mark.parametrize("raises", [False, True], ids=["exits", "raises"])
def test_a_failed_stop_reports_the_stops_it_confirmed(home: Path, raises: bool) -> None:
    dispatch_profile(home)
    write(home / ".agent-vault" / "current-version", "0.2.0\n")
    install_launcher(home, "agent-vault", "legacy agent-vault\n")
    world = World(home)
    world.start("agent-vault", "legacy")
    world.start("agent-dispatch", "legacy")
    world.failures[("agent-vault", "stop")] = 3

    def runner(argv: Sequence[str], env: Mapping[str, str], timeout: float, log: Path) -> int:
        code = world.runner(argv, env, timeout, log)
        if raises and world.verbs[-1][:2] == ("agent-vault", ("stop",)):
            raise OSError(5, "launcher unreadable")
        return code

    footprints = FakeFootprints(home, {**DISPATCH, "agent-vault": ("0.2.0", ("agent-vault",))})
    steps = receivers.ReceiverSteps(
        footprint=None, footprints=footprints, runner=runner, retire=world.retire,
    )

    result = run(migration.apply, home, steps, enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    quiesce = next(step for step in result["steps"] if step["step"] == "quiesce")
    assert ("launcher unreadable" if raises else "agent-vault stop exited 3") in quiesce["error"]
    assert quiesce["result"]["stopped"] == ["agent-dispatch"]
    assert quiesce["result"]["waitingFor"] == []
    assert detaching.summarize(result, "legacy")["stopped"] == ["agent-dispatch"]
    assert world.side("agent-dispatch") == "legacy"


def test_a_timed_out_drain_whose_restart_fails_warns_the_services_stay_down(home: Path) -> None:
    dispatch_profile(home)
    world = World(home)
    world.start("agent-dispatch", "legacy")
    tool = home / ".agent-dispatch" / "tool.py"
    world.running["holder"] = ProcessInfo(69999, None, world.python, f'"{world.python}" "{tool}"')
    world.failures[("agent-dispatch", "_ensure-coordinator")] = 4

    result = run(
        migration.apply, home, world.steps(FakeFootprints(home, DISPATCH)),
        enumerator=world.enumerate,
    )

    assert result["outcome"] == "stopped-before-copy", result
    assert "agent-dispatch start exited 4" in result["resumeError"]
    assert world.side("agent-dispatch") is None
    summary = detaching.summarize(result, migration.read_selector(home))
    assert summary["stopped"] == ["agent-dispatch"] and summary["started"] == []
    advice = " | ".join(summary["advice"])
    assert "agent-dispatch start exited 4" in advice and "they stay down" in advice


def test_resume_starts_every_stopped_service_when_one_start_fails(home: Path) -> None:
    dispatch_profile(home)
    write(home / ".agent-vault" / "current-version", "0.2.0\n")
    install_launcher(home, "agent-vault", "legacy agent-vault\n")
    world = World(home)
    world.start("agent-vault", "legacy")
    world.start("agent-dispatch", "legacy")
    world.failures[("agent-vault", "stop")] = 3
    world.failures[("agent-vault", "start")] = 5
    footprints = FakeFootprints(home, {**DISPATCH, "agent-vault": ("0.2.0", ("agent-vault",))})

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    assert "agent-vault start exited 5" in result["resumeError"]
    # The vault's failure does not leave the services after it stopped.
    assert world.side("agent-dispatch") == "legacy"
    resumed = next(step for step in result["steps"] if step["step"] == "resume")
    assert resumed["result"]["started"] == ["agent-dispatch"]
    assert "agent-vault start exited 5" in resumed["error"]


def gated(world: World) -> tuple[receivers.Runner, list[str]]:
    """``world``'s runner behind the shared maintenance gate every global launcher runs.

    Returns the runner and the tokens its verbs carried; an invocation the gate
    refuses exits 126 and acts on nothing, as the installed launchers do.
    """
    facade = migration._installation_context()
    carried: list[str] = []

    def admitted(env: Mapping[str, str]) -> bool:
        inspection = facade._maintenance_inspection(
            profile=world.home, plugin_root=None, current_time=datetime.now(timezone.utc),
            host=socket.gethostname(), pid_is_live=lambda pid: True,
        )
        return inspection["state"] == "inactive" or bool(
            inspection["state"] == "active" and facade._maintenance_admitted(inspection, env)
        )

    def runner(argv: Sequence[str], env: Mapping[str, str], timeout: float, log: Path) -> int:
        token = env.get(lifecycle.admission_env())
        if token:
            carried.append(token)
        # The window stays shut to anything that does not carry the owner's token.
        assert not admitted({k: v for k, v in env.items() if k != lifecycle.admission_env()}) or (
            not (world.home / ".copilot-extensions" / "maintenance").exists()
        )
        if not admitted(env):
            world.verbs.append(("refused", tuple(argv[-1:]), "gate"))
            return 126
        return world.runner(argv, env, timeout, log)

    return runner, carried


def test_gated_lifecycle_verbs_run_under_the_migrations_own_maintenance(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_profile(home)
    write(home / ".agent-vault" / "current-version", "0.2.0\n")
    install_launcher(home, "agent-vault", "legacy agent-vault\n")
    # A token the invoking shell happened to carry is never what a verb presents.
    monkeypatch.setenv(lifecycle.admission_env(), "f" * 48)
    world = World(home)
    world.start("agent-vault", "legacy")
    world.start("agent-dispatch", "legacy")
    runner, carried = gated(world)
    footprints = FakeFootprints(home, {**DISPATCH, "agent-vault": ("0.2.0", ("agent-vault",))})
    steps = receivers.ReceiverSteps(
        footprints=footprints, runner=runner, retire=world.retire, monitor=world.monitor,
    )

    applied = run(migration.apply, home, steps, enumerator=world.enumerate)

    assert applied["outcome"] == "applied", applied
    assert [(app, verb) for app, verb, _side in world.verbs] == [
        ("agent-dispatch", ("_stop-coordinator",)), ("agent-vault", ("stop",)),
        ("agent-vault", ("start",)), ("agent-dispatch", ("_ensure-coordinator",)),
    ]
    assert len(carried) == 4 and len(set(carried)) == 1 and carried[0] != "f" * 48
    assert world.side("agent-dispatch") == "new" and world.side("agent-vault") == "new"
    # The token never reaches a command line, the journal or the completion notice.
    recorded = json.dumps(applied) + "".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in (home / ".copilot-extensions").rglob("*") if path.is_file()
        and path.suffix in (".json", ".log")
    )
    assert carried[0] not in recorded
    assert not any(carried[0] in " ".join(map(str, env.values())) for env in [
        {k: v for k, v in env.items() if k != lifecycle.admission_env()}
        for env in world.environments
    ])


@pytest.mark.parametrize(("options", "expected"), [
    ('--configuration-root "{root}" --foreground', ("--configuration-root", "{root}")),
    ('--configuration-root="{root}" --foreground', ("--configuration-root", "{root}")),
    ('--configuration-root "{root}" --native-default-owner --foreground', ()),
    ("--foreground --persistent", ()),
], ids=["separate", "equals", "native-default-owner", "no-root"])
@pytest.mark.parametrize("activation", ["activated", "unactivated"])
def test_a_vault_stops_and_starts_with_the_configuration_root_it_ran_with(
    home: Path, options: str, expected: tuple[str, ...], activation: str,
) -> None:
    dispatch_profile(home)
    write(home / ".agent-vault" / "current-version", "0.2.0\n")
    install_launcher(home, "agent-vault", "legacy agent-vault\n")
    write(home / ".worktree-manager" / "current-version", "1.0\n")
    install_launcher(home, "worktree-manager", "legacy worktree-manager\n")
    root = home.parent / "adopted repo"
    root.mkdir()
    world = World(home)
    world.vault_options = options.format(root=root)
    world.start("agent-vault", "legacy")
    world.start("agent-dispatch", "legacy")
    # A failed activation makes the compensation stop the incoming vault as well.
    footprints = FakeFootprints(
        home, {
            **DISPATCH, "agent-vault": ("0.2.0", ("agent-vault",)),
            "worktree-manager": ("2.0", ("worktree-manager",)),
        },
        unactivated=("worktree-manager",) if activation == "unactivated" else (),
    )
    carried = tuple(part.format(root=root) for part in expected)
    # The plan's operator commands for the holder carry the same root.
    advice = services.classify(world.running["agent-vault"])
    assert advice["stop"] == ["agent-vault", *carried, "stop"]
    assert advice["start"] == ["agent-vault", *carried, "start"]

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    vault = [
        (verb, side, options)
        for (app, options), (_app, verb, side) in zip(world.options, world.verbs)
        if app == "agent-vault"
    ]
    if activation == "activated":
        assert result["outcome"] == "applied", result
        assert [(verb, side) for verb, side, _ in vault] == [
            (("stop",), "legacy"), (("start",), "new"),
        ]
    else:
        assert result["outcome"] == "failed", result
        assert [(verb, side) for verb, side, _ in vault] == [
            (("stop",), "legacy"), (("start",), "new"), (("stop",), "new"),
            (("start",), "legacy"),
        ]
    assert [options for _verb, _side, options in vault] == [carried] * len(vault)


def test_a_census_root_with_spaces_keeps_its_argument_boundaries(tmp_path: Path) -> None:
    root = tmp_path / "adopted repo"
    root.mkdir()
    raw = f"python3\0-m\0agent_vault\0--configuration-root\0{root}\0service\0\0run\0".encode()
    command, argv = processes.linux_command(raw)
    assert argv is not None and argv[4:] == (str(root), "service", "", "run")
    assert command == f"python3 -m agent_vault --configuration-root {root} service  run"

    def prefix(cmdline: str, argv: tuple[str, ...] | None = None) -> tuple[str, ...]:
        return lifecycle.configuration_prefix([ProcessInfo(7, 1, None, cmdline, None, argv)])

    expected = ("--configuration-root", str(root))
    assert prefix(command, argv) == expected
    assert prefix(f"python3 -m agent_vault --configuration-root {root} service run") == expected
    assert prefix(f"python3 -m agent_vault --configuration-root={root} --foreground") == expected
    missing = tmp_path / "gone repo"
    assert lifecycle.configuration_prefix([ProcessInfo(
        7, 1, None, None, None, ("agent_vault", "--configuration-root", str(missing)),
    )]) == ("--configuration-root", str(missing))


def test_a_failed_stop_resumes_only_the_services_whose_stop_ran(home: Path) -> None:
    dispatch_profile(home)
    write(home / ".agent-vault" / "current-version", "0.2.0\n")
    install_launcher(home, "agent-vault", "legacy agent-vault\n")
    world = World(home)
    world.start("agent-vault", "legacy")
    world.start("agent-dispatch", "legacy")
    world.failures[("agent-dispatch", "_stop-coordinator")] = 126
    footprints = FakeFootprints(home, {**DISPATCH, "agent-vault": ("0.2.0", ("agent-vault",))})

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    # The vault's stop never ran, so it is never "started" again; dispatch's outcome
    # is unknown, so it is.
    assert [(app, verb) for app, verb, _side in world.verbs] == [
        ("agent-dispatch", ("_stop-coordinator",)), ("agent-dispatch", ("_ensure-coordinator",)),
    ]
    assert world.side("agent-vault") == "legacy"
    quiesce = next(step for step in result["steps"] if step["step"] == "quiesce")
    assert quiesce["result"]["stopped"] == []
    assert quiesce["result"]["uncertain"] == ["agent-dispatch"]
    resumed = next(step for step in result["steps"] if step["step"] == "resume")
    assert resumed["result"]["started"] == ["agent-dispatch"]


def test_plan_refuses_installed_gates_that_would_refuse_the_migrations_own_verbs(
    home: Path,
) -> None:
    dispatch_profile(home)
    payload = home.parent / "payload"
    write(home / ".agent-dispatch" / "payload-dir", f"{payload}\n")
    gate = write(payload / "scripts" / "installation-context" / "installation-context.sh", "old\n")
    marked = lifecycle.ADMISSION_MARKER.decode() + "\n"
    write(home / ".agent-dispatch" / "bin" / "installation-context"
          / "_installation_context_maintenance.py", marked)
    footprint = home.parent / "footprint"
    footprint.mkdir()
    world = World(home)
    steps = world.steps(FakeFootprints(home, DISPATCH), footprint)

    report = migration.plan(home, steps, enumerator=world.enumerate)

    refusal = next(
        r for r in report["refusals"] if r["reason"] == "maintenance-admission-unsupported"
    )
    assert refusal["apps"] == {"agent-dispatch": [str(gate)]}

    write(gate, marked)
    report = migration.plan(home, steps, enumerator=world.enumerate)
    assert "maintenance-admission-unsupported" not in reasons(report)


def stale_gates(source: Path) -> str:
    """Give ``source`` one marked gate, one ignored snapshot and one stale wheel member."""
    write(source / "scripts" / "installation-context" / "installation-context.sh",
          lifecycle.ADMISSION_MARKER.decode() + "\n")
    # A frozen snapshot no launcher consults is not a gate.
    write(source / "scripts" / "snapshot" / "libs" / "installation-context"
          / "installation-context.sh", "old\n")
    wheel = source / "wheels" / "agent_dispatch-0.2.0-py3-none-any.whl"
    wheel.parent.mkdir(parents=True)
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("agent_dispatch/_installation_context_maintenance.py", "old\n")
    return f"{wheel}!agent_dispatch/_installation_context_maintenance.py"


def test_stage_refuses_a_footprint_whose_gates_would_refuse_the_migrations_own_verbs(
    home: Path,
) -> None:
    dispatch_profile(home)
    stale: list[str] = []

    class Producing(FakeFootprints):
        def produce(
            self, home: Path, output: Path, deadline: float, *,
            running_apps: Sequence[str] = (),
        ) -> Path:
            stale.append(stale_gates(output / "apps" / "agent-dispatch"))
            return super().produce(home, output, deadline, running_apps=running_apps)

    world = World(home)
    world.start("agent-dispatch", "legacy")

    result = run(migration.apply, home, world.steps(Producing(home, DISPATCH)),
                 enumerator=world.enumerate)

    assert result["outcome"] != "applied", result
    error = result["error"]
    assert error.startswith("RuntimeError: stage refused") and "maintenance-admission" in error
    assert json.dumps(stale[0])[1:-1] in error
    assert "snapshot" not in error
    assert world.verbs == [] and world.side("agent-dispatch") == "legacy"
    assert migration.read_selector(home) == "legacy"


def test_plan_refuses_a_prepared_footprint_whose_gates_would_refuse_the_migrations_own_verbs(
    home: Path,
) -> None:
    dispatch_profile(home)
    footprint = home.parent / "footprint"
    member = stale_gates(footprint / "apps" / "agent-dispatch")
    world = World(home)
    steps = world.steps(FakeFootprints(home, DISPATCH), footprint)

    report = migration.plan(home, steps, enumerator=world.enumerate)

    refusal = next(
        r for r in report["refusals"]
        if r["reason"] == "maintenance-admission-unsupported" and r["step"] == "stage"
    )
    assert refusal["apps"] == {"agent-dispatch": [member]}


def test_keep_starts_every_stopped_service_when_one_start_fails(home: Path) -> None:
    install_launcher(home, "agent-vault", "new agent-vault\n")
    install_launcher(home, "agent-dispatch", "new agent-dispatch\n")
    world = World(home)
    world.failures[("agent-vault", "start")] = 5
    steps = world.steps(FakeFootprints(home, {}))
    steps.stopped = ["agent-vault", "agent-dispatch"]
    context = cast("migration.Context", SimpleNamespace(
        home=home, migration_id="m1", direction=migration.FORWARD, manager_daemons=[],
    ))

    with pytest.raises(RuntimeError, match="agent-vault start exited 5") as raised:
        steps.keep(context)

    assert world.side("agent-dispatch") == "new"
    assert getattr(raised.value, "partial", None) == {"started": ["agent-dispatch"]}


def test_a_failed_launcher_restore_keeps_the_incoming_footprint_whole(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_profile(home)
    write(home / ".worktree-manager" / "current-version", "1.0\n")
    install_launcher(home, "worktree-manager", "legacy worktree-manager\n")
    world = World(home)
    world.start("agent-dispatch", "legacy")
    world.start("worktree-manager", "legacy")
    # The incoming footprint activates whole; only its first service start fails.
    world.once[("agent-dispatch", "_ensure-coordinator")] = 4
    footprints = FakeFootprints(
        home, {**DISPATCH, "worktree-manager": ("2.0", ("worktree-manager",))},
    )
    restore = services.restore
    incoming: dict[str, Any] = {}

    def locked_restore(
        target: Path, record: dict[str, Any], directory: Path,
    ) -> dict[str, Any]:
        if incoming:
            return restore(target, record, directory)
        # Windows refuses to replace a launcher in use after the first was deleted.
        incoming.update(tree(services.bin_dir(home)))
        (services.bin_dir(home) / launcher_name("agent-dispatch")).unlink()
        raise PermissionError(13, "launcher in use")

    monkeypatch.setattr(services, "restore", locked_restore)

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    assert "resumeError" not in result
    assert result["resumeSkipped"] == "switch-committed"
    recorded = journal(result)
    assert recorded["state"] == "switched"
    assert "launcher in use" in recorded["compensationError"]
    # The selector, the launchers and the services all stay on the incoming side.
    assert selector(home) == "new\n"
    assert tree(services.bin_dir(home)) == incoming
    assert world.side("agent-dispatch") == "new"
    assert world.retired[-1] == home / ".copilot-extensions" / "apps" / "worktree-manager"
    kept = next(step["result"] for step in result["steps"] if step["step"] == "keep")
    assert kept["started"] == ["agent-dispatch"]


def test_a_partial_activation_that_must_be_kept_leaves_its_services_stopped(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_profile(home)
    write(home / ".worktree-manager" / "current-version", "1.0\n")
    install_launcher(home, "worktree-manager", "legacy worktree-manager\n")
    legacy_bin = tree(services.bin_dir(home))
    world = World(home)
    world.start("agent-dispatch", "legacy")
    world.start("worktree-manager", "legacy")
    # The Manager never activates, so its outgoing launcher stays beside the incoming ones.
    footprints = FakeFootprints(
        home, {**DISPATCH, "worktree-manager": ("2.0", ("worktree-manager",))},
        unactivated=("worktree-manager",),
    )
    restore = services.restore
    incoming: dict[str, Any] = {}

    def locked_restore(
        target: Path, record: dict[str, Any], directory: Path,
    ) -> dict[str, Any]:
        if incoming:
            return restore(target, record, directory)
        incoming.update(tree(services.bin_dir(home)))
        raise PermissionError(13, "launcher in use")

    monkeypatch.setattr(services, "restore", locked_restore)

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    assert result["resumeSkipped"] == "switch-committed"
    assert journal(result)["state"] == "switched"
    assert selector(home) == "new\n"
    assert tree(services.bin_dir(home)) == incoming
    # Nothing starts through the mixed launchers, and the Manager is not handed off.
    assert world.verbs[-1] == ("agent-dispatch", ("_stop-coordinator",), "new")
    assert world.side("agent-dispatch") is None
    assert world.retired == []
    keep = next(step for step in result["steps"] if step["step"] == "keep")
    assert "services left stopped" in keep["error"]
    assert keep["result"]["started"] == []
    assert {
        (problem["reason"], problem.get("app") or problem.get("name"))
        for problem in keep["result"]["unqualified"]
    } == {
        ("app-not-activated", "worktree-manager"),
        ("launcher-still-outgoing", launcher_name("worktree-manager")),
    }
    advice = " | ".join(detaching.summarize(result, "new")["advice"])
    assert "migrate --rollback --detach" in advice
    assert journal(result)["restart"] == ["agent-dispatch"]

    # The advised rollback returns the outgoing footprint whole, services included.
    world.verbs.clear()
    rolled = run(migration.rollback, home, world.steps(footprints), enumerator=world.enumerate)

    assert rolled["outcome"] == "rolled-back", rolled
    assert selector(home) == "legacy\n"
    assert tree(services.bin_dir(home)) == legacy_bin
    assert world.side("agent-dispatch") == "legacy"
    switched = next(step["result"] for step in rolled["steps"] if step["step"] == "switch")
    assert switched["started"] == ["agent-dispatch"]
    assert ("agent-dispatch", ("_ensure-coordinator",), "legacy") in world.verbs


def test_a_failed_selector_revert_puts_the_incoming_launchers_back(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_profile(home)
    write(home / ".worktree-manager" / "current-version", "1.0\n")
    install_launcher(home, "worktree-manager", "legacy worktree-manager\n")
    world = World(home)
    world.start("agent-dispatch", "legacy")
    world.once[("agent-dispatch", "_ensure-coordinator")] = 4
    footprints = FakeFootprints(
        home, {**DISPATCH, "worktree-manager": ("2.0", ("worktree-manager",))},
    )
    write_selector = migration.write_selector
    incoming: dict[str, Any] = {}

    def failing_revert(target: Path, value: str) -> None:
        if value == "legacy":
            raise OSError(28, "no space left")
        write_selector(target, value)

    restore = services.restore

    def recording_restore(target: Path, record: dict[str, Any], directory: Path) -> Any:
        if not incoming:
            incoming.update(tree(services.bin_dir(home)))
        return restore(target, record, directory)

    monkeypatch.setattr(migration, "write_selector", failing_revert)
    monkeypatch.setattr(services, "restore", recording_restore)

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    assert result["resumeSkipped"] == "switch-committed"
    recorded = journal(result)
    assert recorded["state"] == "switched" and "no space left" in recorded["selectorError"]
    assert selector(home) == "new\n"
    assert tree(services.bin_dir(home)) == incoming
    assert world.side("agent-dispatch") == "new"


def test_a_selector_revert_that_lands_before_failing_resumes_the_outgoing_side(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_profile(home)
    write(home / ".worktree-manager" / "current-version", "1.0\n")
    install_launcher(home, "worktree-manager", "legacy worktree-manager\n")
    legacy_bin = tree(services.bin_dir(home))
    world = World(home)
    world.start("agent-dispatch", "legacy")
    world.once[("agent-dispatch", "_ensure-coordinator")] = 4
    footprints = FakeFootprints(
        home, {**DISPATCH, "worktree-manager": ("2.0", ("worktree-manager",))},
    )
    write_selector = migration.write_selector

    def unsynced_revert(target: Path, value: str) -> None:
        write_selector(target, value)
        if value == "legacy":
            # The rename landed; only the directory sync after it failed.
            raise OSError(5, "directory sync failed")

    monkeypatch.setattr(migration, "write_selector", unsynced_revert)

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    assert "resumeSkipped" not in result
    recorded = journal(result)
    assert recorded["state"] == "failed"
    assert "directory sync failed" in recorded["selectorError"]
    assert selector(home) == "legacy\n"
    assert tree(services.bin_dir(home)) == legacy_bin
    assert world.side("agent-dispatch") == "legacy"
    assert world.retired == [home / ".worktree-manager"]
    assert world.outcomes == ["no-other"]
    assert not [step for step in result["steps"] if step["step"] == "keep"]


def test_an_unreadable_selector_after_the_revert_holds_maintenance_and_services(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_profile(home)
    world = World(home)
    world.start("agent-dispatch", "legacy")
    world.once[("agent-dispatch", "_ensure-coordinator")] = 4
    write_selector = migration.write_selector
    path = home / ".copilot-extensions" / "install-footprint"

    def corrupting_revert(target: Path, value: str) -> None:
        if value != "legacy":
            write_selector(target, value)
            return
        write(path, "garbage\n")
        raise OSError(5, "directory sync failed")

    monkeypatch.setattr(migration, "write_selector", corrupting_revert)

    result = run(
        migration.apply, home, world.steps(FakeFootprints(home, DISPATCH)),
        enumerator=world.enumerate,
    )

    assert result["outcome"] == "failed", result
    assert result["uncertain"] == result["resumeSkipped"] == "selector-uncertain"
    # Neither side is started, and maintenance stays held for the operator.
    assert world.side("agent-dispatch") is None
    assert ("agent-dispatch", ("_ensure-coordinator",), "legacy") not in world.verbs
    held = result["maintenance"]
    assert held["released"] is False and held["held"] == "selector-uncertain"
    assert Path(held["marker"]).exists()
    notice = json.loads(Path(held["sidecar"]).read_text(encoding="utf-8"))
    assert notice["status"] == "active" and "selector-uncertain" in notice["summary"]
    recorded = journal(result)
    assert recorded["state"] == "selector-uncertain"
    assert recorded["restart"] == ["agent-dispatch"]
    assert "directory sync failed" in recorded["selectorError"]
    assert recorded["selectorReadError"]
    assert not [step for step in result["steps"] if step["step"] in ("keep", "resume")]
    recovery = result["recovery"]
    assert str(path) in recovery and "'legacy'" in recovery
    assert held["marker"] in recovery and "agent-dispatch _ensure-coordinator" in recovery
    advice = detaching.summarize(result, None)["advice"]
    assert advice == [recovery]
    # The fence ended with the migration; its recovery hold keeps writers pinned
    # to either footprint out until the selector is repaired.
    monkeypatch.delenv(follow.FENCE_OWNER_ENV, raising=False)
    assert not follow.fence_active(home)
    assert "recoveryHoldError" not in result
    assert str(follow.recovery_path(home)) in recovery
    with pytest.raises(follow.FenceRefused, match="selector unreadable"):
        follow.admit(home, timeout=0)
    write(path, "legacy\n")
    follow.admit(home, timeout=0)


def test_a_failed_state_comparison_after_the_unswitch_keeps_the_incoming_footprint(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_profile(home)
    world = World(home)
    world.start("agent-dispatch", "legacy")
    world.once[("agent-dispatch", "_ensure-coordinator")] = 4
    fingerprint = states.fingerprint
    calls: list[bool] = []

    def unreadable(state: states.StateMap, *, new_side: bool) -> dict[str, str]:
        calls.append(new_side)
        if len(calls) > 1:
            raise PermissionError(13, "state file unreadable")
        return fingerprint(state, new_side=new_side)

    monkeypatch.setattr(states, "fingerprint", unreadable)

    result = run(
        migration.apply, home, world.steps(FakeFootprints(home, DISPATCH)),
        enumerator=world.enumerate,
    )

    assert result["outcome"] == "failed", result
    assert "state file unreadable" in result["error"]
    assert result["resumeSkipped"] == "switch-committed"
    recorded = journal(result)
    assert recorded["state"] == "switched"
    assert "state file unreadable" in recorded["fingerprintError"]
    # The comparison failed after the outgoing launchers were restored: they go back.
    assert selector(home) == "new\n"
    assert (services.bin_dir(home) / launcher_name("agent-dispatch")).read_text(
        encoding="utf-8",
    ) == "new agent-dispatch\n"
    assert world.side("agent-dispatch") == "new"
    kept = next(step["result"] for step in result["steps"] if step["step"] == "keep")
    assert kept["started"] == ["agent-dispatch"]


def test_a_failing_progress_log_never_keeps_stopped_services_down(home: Path) -> None:
    dispatch_profile(home)
    world = World(home)
    world.start("agent-dispatch", "legacy")
    tool = home / ".agent-dispatch" / "tool.py"
    world.running["holder"] = ProcessInfo(69999, None, world.python, f'"{world.python}" "{tool}"')
    lines: list[str] = []

    def progress(message: str) -> None:
        if "quiesce: done" in lines:
            raise OSError(28, "no space left for progress.log")
        lines.append(message)

    result = migration.apply(
        home, world.steps(FakeFootprints(home, DISPATCH)), owner_session="session-1",
        drain_timeout=0, enumerator=world.enumerate, progress=progress,
    )

    assert result["outcome"] == "stopped-before-copy", result
    assert "resumeError" not in result
    assert world.side("agent-dispatch") == "legacy"
    assert "no space left for progress.log" in result["progressError"]
    resumed = next(step for step in result["steps"] if step["step"] == "resume")
    assert resumed["result"]["started"] == ["agent-dispatch"]
    assert lines[-1] == "quiesce: done"


def test_a_failed_activation_restores_launchers_and_the_outgoing_manager(home: Path) -> None:
    dispatch_profile(home)
    write(home / ".worktree-manager" / "current-version", "1.0\n")
    install_launcher(home, "worktree-manager", "legacy worktree-manager\n")
    legacy_bin = tree(services.bin_dir(home))
    world = World(home)
    world.start("agent-dispatch", "legacy")
    world.start("worktree-manager", "legacy")
    footprints = FakeFootprints(
        home, {**DISPATCH, "worktree-manager": ("2.0", ("worktree-manager",))},
        unactivated=("worktree-manager",),
    )

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    assert "app-not-activated" in result["error"]
    assert "resumeSkipped" not in result
    assert world.verbs == [
        ("agent-dispatch", ("_stop-coordinator",), "legacy"),
        ("agent-dispatch", ("_ensure-coordinator",), "new"),
        ("agent-dispatch", ("_stop-coordinator",), "new"),
        ("worktree-manager", ("mux-daemon", "ensure"), "legacy"),
        ("agent-dispatch", ("_ensure-coordinator",), "legacy"),
    ]
    assert world.retired == [home / ".worktree-manager"]
    # Handed back once the selector names legacy again, so the guard acts on it.
    assert world.outcomes == ["no-other"]
    handoff = next(step for step in result["steps"] if step["step"] == "handoff")
    assert "error" not in handoff and "handoffError" not in journal(result)
    assert tree(services.bin_dir(home)) == legacy_bin
    assert selector(home) == "legacy\n"
    assert journal(result)["state"] == "failed"
    resumed = next(step["result"] for step in result["steps"] if step["step"] == "resume")
    assert resumed["started"] == ["agent-dispatch"]


def test_an_incoming_writer_outliving_its_stop_keeps_the_incoming_footprint(
    home: Path,
) -> None:
    dispatch_profile(home)
    write(home / ".worktree-manager" / "current-version", "1.0\n")
    install_launcher(home, "worktree-manager", "legacy worktree-manager\n")
    world = World(home)
    world.start("agent-dispatch", "legacy")
    # The incoming coordinator acknowledges its stop but never exits.
    world.lingering[("agent-dispatch", "new")] = 10**6
    footprints = FakeFootprints(
        home, {**DISPATCH, "worktree-manager": ("2.0", ("worktree-manager",))},
        unactivated=("worktree-manager",),
    )

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    recorded = journal(result)
    assert recorded["state"] == "switched"
    assert "still running after their stop" in recorded["compensationError"]
    unswitch = next(step for step in result["steps"] if step["step"] == "unswitch")
    assert unswitch["result"]["stopped"] == ["agent-dispatch"]
    assert [holder["class"] for holder in unswitch["result"]["waitingFor"]] == ["service"]
    # Nothing was handed back while it can still write the incoming state.
    assert selector(home) == "new\n"
    assert (services.bin_dir(home) / launcher_name("agent-dispatch")).read_text(
        encoding="utf-8",
    ) == "new agent-dispatch\n"
    assert world.retired == []


def test_compensation_waits_for_incoming_writers_to_exit_before_restoring(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_profile(home)
    write(home / ".worktree-manager" / "current-version", "1.0\n")
    install_launcher(home, "worktree-manager", "legacy worktree-manager\n")
    legacy_bin = tree(services.bin_dir(home))
    world = World(home)
    world.start("agent-dispatch", "legacy")
    # The incoming coordinator exits two process scans after acknowledging its stop.
    world.lingering[("agent-dispatch", "new")] = 2
    footprints = FakeFootprints(
        home, {**DISPATCH, "worktree-manager": ("2.0", ("worktree-manager",))},
        unactivated=("worktree-manager",),
    )
    restore = services.restore
    running_at_restore: list[str | None] = []

    def recording_restore(target: Path, record: dict[str, Any], directory: Path) -> Any:
        running_at_restore.append(world.side("agent-dispatch"))
        return restore(target, record, directory)

    monkeypatch.setattr(services, "restore", recording_restore)

    result = migration.apply(
        home, world.steps(footprints), owner_session="session-1", drain_timeout=30,
        drain_interval=0, enumerator=world.enumerate,
    )

    assert result["outcome"] == "failed", result
    assert journal(result)["state"] == "failed"
    # The outgoing launchers came back only once the incoming coordinator had exited.
    assert running_at_restore == [None]
    assert selector(home) == "legacy\n"
    assert tree(services.bin_dir(home)) == legacy_bin
    assert world.side("agent-dispatch") == "legacy"


def test_rollback_keeps_services_an_earlier_kept_failure_left_down(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_profile(home)
    write(home / ".agent-vault" / "current-version", "0.2.0\n")
    write(home / ".agent-vault" / "config.json", "{}\n")
    install_launcher(home, "agent-vault", "legacy agent-vault\n")
    world = World(home)
    world.start("agent-vault", "legacy")
    world.start("agent-dispatch", "legacy")
    footprints = FakeFootprints(home, {**DISPATCH, "agent-vault": ("0.2.0", ("agent-vault",))})
    applied = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)
    assert applied["outcome"] == "applied", applied
    # As a kept failure leaves it: the coordinator is down and the journal owes it a start.
    path = states.migration_dir(home, applied["migrationId"]) / "journal.json"
    recorded = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({
        **recorded, "state": "switched", "keepError": "StepFailed: services left stopped",
        "restart": ["agent-dispatch"],
    }), encoding="utf-8")
    world.running.pop("agent-dispatch")
    # On the way back the vault cannot start once the coordinator has written legacy state.
    world.failures[("agent-vault", "start")] = 5
    start = world.start

    def writing_start(app: str, side: str) -> None:
        start(app, side)
        if app == "agent-dispatch" and side == "legacy":
            write(home / ".agent-dispatch" / "data" / "late.json", "{}\n")

    monkeypatch.setattr(world, "start", writing_start)

    rolled = run(migration.rollback, home, world.steps(footprints), enumerator=world.enumerate)

    assert rolled["outcome"] == "failed", rolled
    assert "incoming services wrote state" in rolled["error"]
    assert selector(home) == "legacy\n"
    keep = next(step for step in rolled["steps"] if step["step"] == "keep")
    assert keep["result"]["started"] == ["agent-dispatch"]
    assert world.side("agent-dispatch") == "legacy"
    # The next recovery still owes both services a start.
    assert journal(rolled)["restart"] == ["agent-dispatch", "agent-vault"]
    advice = " | ".join(detaching.summarize(rolled, "legacy")["advice"])
    assert "migrate --apply --detach" in advice

    # The advised re-apply starts the vault that the kept rollback left down.
    del world.failures[("agent-vault", "start")]
    reapplied = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert reapplied["outcome"] == "applied", reapplied
    switched = next(step["result"] for step in reapplied["steps"] if step["step"] == "switch")
    assert switched["restart"] == ["agent-vault"]
    assert sorted(switched["started"]) == ["agent-dispatch", "agent-vault"]
    assert world.side("agent-vault") == "new" and world.side("agent-dispatch") == "new"


def reasons(report: dict[str, Any]) -> set[str]:
    return {refusal["reason"] for refusal in report["refusals"]}


def test_plan_names_missing_receivers_and_unpublished_applications(home: Path) -> None:
    legacy_profile(home)
    footprint = home.parent / "footprint"
    footprint.mkdir()
    world = World(home)
    world.start("agent-dispatch", "legacy")
    world.start("worktree-manager", "legacy")
    before = tree(home)

    report = migration.plan(
        home, world.steps(FakeFootprints(home, {}), footprint), enumerator=world.enumerate,
    )

    assert {"stage-apps-missing", "service-launcher-missing", "manager-launcher-missing"} <= (
        reasons(report)
    )
    missing = next(r for r in report["refusals"] if r["reason"] == "stage-apps-missing")
    assert missing["apps"] == ["agent-dispatch"]
    assert tree(home) == before

    carried = FakeFootprints(home, DISPATCH, dependencies={"agent-dispatch": ("agent-ssh",)})
    report = migration.plan(home, world.steps(carried, footprint), enumerator=world.enumerate)
    assert "stage-includes-ssh-carrier" in reasons(report)
    assert "stage-apps-missing" not in reasons(report)


def test_a_shared_root_companion_is_never_published_or_left_writing_the_legacy_root(
    home: Path,
) -> None:
    dispatch_profile(home)
    footprint = home.parent / "footprint"
    footprint.mkdir()
    world = World(home)
    assert receivers.footprint_applications(home) == ("worktree-manager", "agent-dispatch")
    report = migration.plan(
        home, world.steps(FakeFootprints(home, DISPATCH), footprint), enumerator=world.enumerate,
    )
    assert "stage-shared-root-companion" not in reasons(report)

    install_launcher(home, "agent-dispatch-service", "legacy dispatch service\n")
    report = migration.plan(
        home, world.steps(FakeFootprints(home, DISPATCH), footprint), enumerator=world.enumerate,
    )

    companion = next(r for r in report["refusals"] if r["reason"] == "stage-shared-root-companion")
    assert companion["apps"] == ["agent-dispatch-service"]
    assert receivers.footprint_applications(home) == ("worktree-manager", "agent-dispatch")


def test_rollback_refuses_without_the_recorded_launchers(home: Path) -> None:
    dispatch_profile(home)
    world = World(home)
    footprints = FakeFootprints(home, DISPATCH)
    applied = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)
    assert applied["outcome"] == "applied", applied
    snapshot = states.migration_dir(home, applied["migrationId"]) / "launchers"
    (snapshot / "launchers.json").unlink()

    report = migration.plan(home, world.steps(footprints), enumerator=world.enumerate)

    assert report["direction"] == migration.BACKWARD
    assert "launcher-snapshot-missing" in reasons(report)


def test_launcher_snapshot_restores_changed_missing_and_extra_variants(home: Path) -> None:
    install_launcher(home, "agent-dispatch", "legacy\n")
    write(services.bin_dir(home) / "agent-dispatch.ps1", "legacy ps1\n")
    install_launcher(home, "unrelated", "keep\n")
    folder = home / "snapshot"
    record = services.snapshot(home, ["agent-dispatch", "agent-ssh"], folder)
    before = tree(services.bin_dir(home))
    assert record["commands"] == ["agent-dispatch"]

    install_launcher(home, "agent-dispatch", "new\n")
    (services.bin_dir(home) / "agent-dispatch.ps1").unlink()
    write(services.bin_dir(home) / "agent-dispatch.sh", "extra\n")
    install_launcher(home, "unrelated", "changed\n")

    assert services.differences(home, record) == sorted(
        [launcher_name("agent-dispatch"), "agent-dispatch.ps1", "agent-dispatch.sh"],
    )
    restored = services.restore(home, services.read_snapshot(folder) or {}, folder)
    assert restored["removed"] == ["agent-dispatch.sh"]
    assert services.differences(home, record) == []
    after = tree(services.bin_dir(home))
    unrelated = launcher_name("unrelated")
    assert {k: v for k, v in after.items() if k != unrelated} == {
        k: v for k, v in before.items() if k != unrelated
    }
    assert (services.bin_dir(home) / unrelated).read_text(encoding="utf-8") == "changed\n"


def test_launcher_restore_repairs_and_reports_a_mode_only_drift(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Matching bytes are not enough on POSIX: a launcher must keep its recorded mode.

    That includes a retry after the chmod of a rewritten launcher failed. Windows
    mode bits mean nothing to a launcher, so there the modes are simulated.
    """
    monkeypatch.setattr(services, "_POSIX", True)
    modes: dict[str, int] = {}

    def set_mode(path: Path, mode: int) -> None:
        if os.name == "nt":
            modes[path.name] = mode
        else:
            os.chmod(path, mode)

    def get_mode(path: Path) -> int:
        return modes.get(path.name, 0o644) if os.name == "nt" else path.stat().st_mode & 0o7777

    if os.name == "nt":
        monkeypatch.setattr(services, "_mode", get_mode, raising=False)
        monkeypatch.setattr(services, "_chmod", set_mode, raising=False)
    path = install_launcher(home, "agent-dispatch", "legacy\n")
    set_mode(path, 0o755)
    folder = home / "snapshot"
    record = services.snapshot(home, ["agent-dispatch"], folder)

    set_mode(path, 0o600)
    assert services.differences(home, record) == [path.name]
    assert services.restore(home, record, folder)["restored"] == [path.name]
    assert get_mode(path) == 0o755
    assert services.differences(home, record) == []

    write(path, "new\n")
    set_mode(path, 0o600)
    attempts: list[int] = []

    def chmod_failing_once(target: Path, mode: int) -> None:
        attempts.append(mode)
        if len(attempts) == 1:
            raise PermissionError("chmod refused")
        set_mode(target, mode)

    monkeypatch.setattr(services, "_chmod", chmod_failing_once, raising=False)
    with pytest.raises(PermissionError):
        services.restore(home, record, folder)
    assert path.read_text(encoding="utf-8") == "legacy\n"
    assert services.differences(home, record) == [path.name]
    assert services.restore(home, record, folder)["restored"] == [path.name]
    assert get_mode(path) == 0o755
    assert services.differences(home, record) == []


def process(cmdline: str, exe: str = "python.exe", pid: int = 4242) -> ProcessInfo:
    return ProcessInfo(pid, None, exe, cmdline)


@pytest.mark.parametrize(("exe", "cmdline", "expected"), [
    ("python.exe", '"python.exe" -B -c "import runpy;runpy.run_module(\'agent_vault.service\')" '
     r"C:\h\.agent-vault\versions\0.2.0\Lib\site-packages --foreground --persistent",
     "agent-vault"),
    ("python.exe", r'"python.exe" -X agent_dispatch_install_dir=C:\h\.agent-dispatch '
     "-m agent_dispatch serve --host 127.0.0.1 --port 1 --passive", "agent-dispatch"),
    (r"C:\h\.agent-worktrees\psmux\psmux.exe", r'"C:\h\.agent-worktrees\psmux\psmux.exe" '
     r"server -s wt-1 -c \"pwsh.exe -File 'C:\h\launch\pane-launch.ps1'\"", "hosted-session"),
    ("copilot.exe", '"copilot.exe" --resume 0123', "hosted-session"),
    ("python.exe", '"python.exe" -m agent_dispatch supervise --once', "dispatch-supervisor"),
    ("python.exe", '"python.exe" -m worktree_manager --project odsp-web', "picker"),
    ("python.exe", '"python.exe" -m agent_worktrees list --json --current --stream --follow',
     "picker-streamer"),
    ("python.exe", r'"python.exe" -I -S -B C:\h\.agent-worktrees\versions\1.0.0'
     r"\.runtime-bootstrap\runtime_launcher.py -m agent_worktrees status-monitor --passive "
     "--control-port 1", "agent-worktrees"),
    (r"C:\h\.local\bin\agent-worktrees.exe", r'"C:\h\.local\bin\agent-worktrees.exe" '
     "status-monitor --passive", "agent-worktrees"),
    ("python.exe", '"python.exe" -m agent_bridge carrier --session one', "bridge-carrier"),
    ("python.exe", '"python.exe" -B -c "import runpy;runpy.run_module(\'agent_bridge\')" start',
     "bridge-daemon"),
    ("notepad.exe", r"notepad.exe C:\h\.agent-dispatch\notes.txt", "unclassified"),
])
def test_classify_names_the_receiver_or_operator_step(
    exe: str, cmdline: str, expected: str,
) -> None:
    record = services.classify(process(cmdline, exe))

    if record["class"] == "service":
        assert record["app"] == expected
        assert record["start"][0] == expected
        # A service without a stop verb is retired by the Manager instead.
        assert record.get("stop", [expected])[0] == expected
        assert "stop" in record or record["retire"]
    else:
        assert record["class"] == expected
        assert record["advice"]


@pytest.mark.parametrize("verb", [
    "status-monitor-restart", "status-monitor-cleanup", "status-monitor-reap-stale",
])
def test_status_monitor_helpers_are_not_the_monitor_service(verb: str) -> None:
    cmdline = f'"python.exe" -m agent_worktrees {verb} --json'

    assert services.service_for(process(cmdline)) is None


@pytest.mark.parametrize("cmdline", [
    '"python.exe" -m agent_worktrees run -- python -m agent_worktrees status-monitor --passive',
    r'"C:\h\.local\bin\agent-worktrees.exe" run -- agent-worktrees status-monitor --passive',
    '"python.exe" -m agent_dispatch run status-monitor',
])
def test_a_program_that_only_names_the_status_monitor_is_not_it(cmdline: str) -> None:
    # Retiring a wrapper by the monitor's receiver would terminate another program.
    assert services.service_for(process(cmdline)) is None


def test_a_bridge_daemon_holds_state_only_where_its_root_records_it(tmp_path: Path) -> None:
    bridge = tmp_path / ".agent-bridge"
    write(bridge / "agent-bridge.4100.lock", "4242\n")
    write(bridge / "agent-bridge.pid", "4343\n")
    other = tmp_path / ".agent-dispatch"
    daemon = '"python.exe" -B -c "import runpy;runpy.run_module(\'agent_bridge\')" start'

    writes = services.state_writers([bridge, other])

    assert writes(process(daemon, pid=4242))
    assert writes(process(daemon, pid=4343))
    assert not writes(process(daemon, pid=4444))
    assert not writes(process('"python.exe" -m agent_bridge carrier start', pid=4242))
    assert not services.state_writers([other])(process(daemon, pid=4242))
    found = processes.census(
        [bridge], writers=writes, enumerator=lambda: [process(daemon, pid=4242)], self_pid=1,
    )
    assert [holder.pid for holder in found.holders] == [4242]


@pytest.mark.parametrize("verb", ["start", "__cell-start"])
def test_an_index_daemon_on_a_shared_interpreter_holds_state_its_root_records(
    tmp_path: Path, verb: str,
) -> None:
    index = tmp_path / ".agent-index"
    write(index / "active.json", json.dumps({
        "active": {"bind": "127.0.0.1", "port": 5, "pid": 4242},
        "previous": {"bind": "127.0.0.1", "port": 6, "pid": 4343},
    }))
    write(index / "run" / "endpoint.json", json.dumps({"transport": "tcp", "pid": 4545}))
    other = tmp_path / ".agent-dispatch"
    # The Windows launch form names a shared base interpreter, never the root.
    base = r"C:\Users\x\AppData\Roaming\uv\python\cpython-3.11-windows-x86_64-none\pythonw.exe"
    daemon = (
        f'"{base}" -I -B -X utf8 -m agent_index {verb} '
        "--host 127.0.0.1 --port 5 --passive"
    )
    assert services.classify(process(daemon, exe=base))["app"] == "agent-index"

    writes = services.state_writers([index, other])

    assert all(writes(process(daemon, exe=base, pid=pid)) for pid in (4242, 4343, 4545))
    assert not writes(process(daemon, exe=base, pid=4444))
    assert not services.state_writers([other])(process(daemon, exe=base, pid=4242))
    found = processes.census(
        [index], writers=writes, enumerator=lambda: [process(daemon, exe=base, pid=4242)],
        self_pid=1,
    )
    assert [holder.pid for holder in found.holders] == [4242]


def test_a_status_monitor_on_a_shared_interpreter_holds_state_its_routing_table_records(
    tmp_path: Path,
) -> None:
    wt = tmp_path / ".agent-worktrees"
    write(wt / "status-monitor-routing" / "active.json", json.dumps({
        "active": {"bind": "127.0.0.1", "port": 52989, "pid": 35036, "process_start_time": "1001"},
        "previous": {"bind": "127.0.0.1", "port": 52988, "pid": 35035, "process_start_time": "1000"},
    }))
    other = tmp_path / ".agent-dispatch"
    base = r"C:\Users\x\AppData\Roaming\uv\python\cpython-3.11\python.exe"
    monitor = f'"{base}" -m agent_worktrees status-monitor --passive --control-port 52989'

    writes = services.state_writers([wt, other])
    assert writes(ProcessInfo(35036, None, base, monitor, started=1001))
    assert writes(ProcessInfo(35035, None, base, monitor, started=1000))
    # Stale routing PID (reused by a newer monitor incarnation) is rejected when start time is known.
    assert not writes(ProcessInfo(35036, None, base, monitor, started=9999))
    # macOS census leaves ProcessInfo.started unset: retain as an unknown-identity drain blocker
    # (footprint_migration_monitor refuses to terminate a process whose started is None).
    assert writes(ProcessInfo(35036, None, base, monitor, started=None))
    assert not writes(ProcessInfo(35099, None, base, monitor, started=1001))
    assert not services.state_writers([other])(ProcessInfo(35036, None, base, monitor, started=1001))

    # Missing process_start_time in status-monitor routing rejects known-identity matches on Win/Linux,
    # while still holding macOS (started=None) writers in the drain.
    wt_no_start = tmp_path / "no-start" / ".agent-worktrees"
    write(wt_no_start / "status-monitor-routing" / "active.json", json.dumps({
        "active": {"bind": "127.0.0.1", "port": 52989, "pid": 35040},
    }))
    no_start_writes = services.state_writers([wt_no_start])
    assert not no_start_writes(ProcessInfo(35040, None, base, monitor, started=1001))
    assert no_start_writes(ProcessInfo(35040, None, base, monitor, started=None))


def test_an_unmarked_dispatch_supervisor_holds_state_via_process_env_attribution(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    legacy = home / ".agent-dispatch"
    app = home / ".copilot-extensions" / "apps" / "agent-dispatch"
    write(legacy / "active.json", json.dumps({
        "active": {"bind": "127.0.0.1", "port": 9847, "pid": 47695, "process_start_time": "5555"},
    }))
    base = r"C:\Users\x\AppData\Roaming\uv\python\cpython-3.11\python.exe"
    supervisor = (
        f'"{base}" -m agent_dispatch supervise --supervisor-id '
        "declared:agent-worker-pools@example-harness-local:general-task-worker"
    )
    coordinator = f'"{base}" -m agent_dispatch serve --host 127.0.0.1 --port 9847'
    envs: dict[int, Mapping[str, str]] = {
        47688: {"USERPROFILE": str(home), "HOME": str(home)},
        47689: {"AGENT_DISPATCH_INSTALL_DIR": str(legacy)},
        32512: {"AGENT_DISPATCH_INSTALL_DIR": str(app)},
        47690: {"COPILOT_EXTENSIONS_CONTEXT": str(home / "cell" / "install.json")},
        # App install root + legacy run dir writes into BOTH roots.
        47691: {"AGENT_DISPATCH_INSTALL_DIR": str(app), "AGENT_DISPATCH_RUN_DIR": str(legacy / "run")},
        # External run dir + unset install dir still writes to default legacy install root.
        47692: {
            "USERPROFILE": str(home),
            "HOME": str(home),
            "AGENT_DISPATCH_RUN_DIR": str(tmp_path / "external-run"),
        },
        # Tilde-prefixed override expands against the observed process's home.
        47693: {
            "USERPROFILE": str(home),
            "HOME": str(home),
            "AGENT_DISPATCH_INSTALL_DIR": "~/.agent-dispatch",
        },
        # Stale inherited VIRTUAL_ENV does not select sys.prefix; shared-base supervisor still writes legacy.
        47694: {
            "USERPROFILE": str(home),
            "HOME": str(home),
            "VIRTUAL_ENV": str(app / "versions" / "0.28.18-dev1" / ".venv"),
        },
        # Windows shared-base spawn_instance() carries the slot via __PYVENV_LAUNCHER__ with VIRTUAL_ENV unset.
        47696: {
            "USERPROFILE": str(home),
            "HOME": str(home),
            "__PYVENV_LAUNCHER__": str(app / "versions" / "0.28.18-dev1" / ".venv" / "Scripts" / "python.exe"),
        },
        # Marked -X agent_dispatch_install_dir=... with neither env var set also attributes to app, not legacy.
        47697: {"USERPROFILE": str(home), "HOME": str(home)},
        # Dot-segment install and run directory overrides canonicalize before matching.
        47698: {"AGENT_DISPATCH_INSTALL_DIR": str(home / "parent" / ".." / ".agent-dispatch")},
        47699: {
            "AGENT_DISPATCH_INSTALL_DIR": str(app),
            "AGENT_DISPATCH_RUN_DIR": str(home / "parent" / ".." / ".agent-dispatch" / "run"),
        },
    }
    marked_app_supervisor = (
        f'"{base}" -X "agent_dispatch_install_dir={app}" -m agent_dispatch supervise '
        "--supervisor-id declared:agent-worker-pools@example-harness-local:general-task-worker"
    )
    reader: services.EnvReader = lambda proc: envs.get(proc.pid)

    legacy_writes = services.state_writers([legacy], env_reader=reader)
    assert legacy_writes(process(supervisor, exe=base, pid=47688))
    assert legacy_writes(process(supervisor, exe=base, pid=47689))
    assert legacy_writes(process(supervisor, exe=base, pid=47691))
    assert legacy_writes(process(supervisor, exe=base, pid=47692))
    assert legacy_writes(process(supervisor, exe=base, pid=47693))
    assert legacy_writes(process(supervisor, exe=base, pid=47694))
    assert legacy_writes(process(supervisor, exe=base, pid=47698))
    assert legacy_writes(process(supervisor, exe=base, pid=47699))
    assert not legacy_writes(process(supervisor, exe=base, pid=32512))
    assert not legacy_writes(process(supervisor, exe=base, pid=47690))
    assert not legacy_writes(process(supervisor, exe=base, pid=47696))
    assert not legacy_writes(process(marked_app_supervisor, exe=base, pid=47697))
    assert not legacy_writes(process(supervisor, exe=base, pid=99999))
    # Routing-record matching for Dispatch verifies process_start_time when recorded.
    assert legacy_writes(ProcessInfo(47695, None, base, coordinator, started=5555))
    assert not legacy_writes(ProcessInfo(47695, None, base, coordinator, started=9999))

    app_writes = services.state_writers([app], env_reader=reader)
    assert app_writes(process(supervisor, exe=base, pid=32512))
    assert app_writes(process(supervisor, exe=base, pid=47691))
    assert app_writes(process(supervisor, exe=base, pid=47696))
    assert app_writes(process(marked_app_supervisor, exe=base, pid=47697))
    assert app_writes(process(supervisor, exe=base, pid=47699))
    assert not app_writes(process(supervisor, exe=base, pid=47688))
    assert not app_writes(process(supervisor, exe=base, pid=47689))
    assert not app_writes(process(supervisor, exe=base, pid=47692))
    assert not app_writes(process(supervisor, exe=base, pid=47693))
    assert not app_writes(process(supervisor, exe=base, pid=47694))
    assert not app_writes(process(supervisor, exe=base, pid=47698))

    # Relative overrides resolve against the writer's own working directory, not the migration's.
    elsewhere = tmp_path / "migration-cwd"
    elsewhere.mkdir()
    contexts: dict[int, tuple[Mapping[str, str], int, Path | None]] = {
        47700: ({"AGENT_DISPATCH_INSTALL_DIR": ".agent-dispatch"}, 1, home),
        47701: (
            {"AGENT_DISPATCH_INSTALL_DIR": str(app), "AGENT_DISPATCH_RUN_DIR": ".agent-dispatch/run"},
            1,
            home,
        ),
        47702: ({"AGENT_DISPATCH_INSTALL_DIR": ".agent-dispatch"}, 1, elsewhere),
    }
    ctx_reader: services.ContextReader = lambda proc: contexts.get(proc.pid)
    ctx_legacy_writes = services.state_writers([legacy], context_reader=ctx_reader)
    assert ctx_legacy_writes(process(supervisor, exe=base, pid=47700))
    assert ctx_legacy_writes(process(supervisor, exe=base, pid=47701))
    assert not ctx_legacy_writes(process(supervisor, exe=base, pid=47702))

    # Symlink aliases resolve through Path.resolve() before normpath (and POSIX resolves symlinks before '..').
    legacy.mkdir(parents=True, exist_ok=True)
    nested = home / "real-sub"
    nested.mkdir(parents=True, exist_ok=True)
    alias_parent = tmp_path / "other-tree"
    alias_parent.mkdir(parents=True, exist_ok=True)
    legacy_link = alias_parent / "link-to-legacy"
    sub_link = alias_parent / "link-to-sub"
    try:
        legacy_link.symlink_to(legacy, target_is_directory=True)
        sub_link.symlink_to(nested, target_is_directory=True)
    except OSError:
        symlink_ready = False
    else:
        symlink_ready = True
    if symlink_ready:
        symlink_envs: dict[int, Mapping[str, str]] = {
            47703: {"AGENT_DISPATCH_INSTALL_DIR": str(legacy_link)},
            47704: {"AGENT_DISPATCH_INSTALL_DIR": str(sub_link / ".." / ".agent-dispatch")},
        }
        symlink_writes = services.state_writers(
            [legacy], env_reader=lambda proc: symlink_envs.get(proc.pid),
        )
        assert symlink_writes(process(supervisor, exe=base, pid=47703))
        if os.name != "nt":
            assert symlink_writes(process(supervisor, exe=base, pid=47704))

    # macOS has no native read_process_context(): unmarked Dispatch supervisors fail closed
    # as operator-stopped drain blockers, while marked app-slot supervisors still attribute cleanly.
    from worktree_manager import footprint_migration_writers as writers_mod

    no_context: services.ContextReader = lambda _proc: None
    assert writers_mod.dispatch_env_matches(
        process(supervisor, exe=base, pid=47705),
        [legacy],
        context_reader=no_context,
        is_supervisor=True,
        platform="darwin",
    )
    assert not writers_mod.dispatch_env_matches(
        process(marked_app_supervisor, exe=base, pid=47706),
        [legacy],
        context_reader=no_context,
        is_supervisor=True,
        platform="darwin",
    )
    assert writers_mod.dispatch_env_matches(
        process(marked_app_supervisor, exe=base, pid=47706),
        [app],
        context_reader=no_context,
        is_supervisor=True,
        platform="darwin",
    )
    # On non-darwin platforms, unavailable context for a non-existent/foreign PID does not match.
    assert not writers_mod.dispatch_env_matches(
        process(supervisor, exe=base, pid=47705),
        [legacy],
        context_reader=no_context,
        is_supervisor=True,
        platform="linux",
    )


def test_lifecycle_verbs_drop_every_footprint_pinned_runtime_location() -> None:
    legacy = r"C:\h\.agent-dispatch"
    scrubbed = services.scrubbed_environment({
        "AGENT_DISPATCH_ROUTING_DIR": legacy, "AGENT_DISPATCH_RUN_DIR": legacy + r"\run",
        "AGENT_VAULT_SOCKET": "vault.sock", "AGENT_VAULT_PIPE": r"\\.\pipe\agent-vault-x",
        "AGENT_VAULT_PID": "vault.pid", "AGENT_VAULT_CORE_RUN_DIR": "core",
        "AGENT_VAULT_TASK_NAME": "AgentVault-x", "AGENT_INDEX_RUN_DIR": "run",
        "AGENT_BRIDGE_CONFIG_DIR": "bridge", "AGENT_RT_ROOT": "rt",
        "AGENT_DISPATCH_URL": "http://127.0.0.1:1", "AGENT_INDEX_DATA_DIR": "data",
        "AGENT_VAULT_KEK_DIR": "kek", "PATH": "bin",
    })

    assert scrubbed == {
        "AGENT_DISPATCH_URL": "http://127.0.0.1:1", "AGENT_INDEX_DATA_DIR": "data",
        "AGENT_VAULT_KEK_DIR": "kek", "PATH": "bin",
    }


def test_setup_runs_without_the_hosting_sessions_pinned_roots(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(home / ".worktree-manager"))
    monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", "legacy")
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(application_footprints, "plan", lambda *_a, **_k: ["planned"])

    def install(applications: list[str], *, stage: bool, deadline: float, **_options: Any) -> None:
        seen.append({"apps": applications, "stage": stage,
                     "root": os.environ.get("WORKTREE_MANAGER_ROOT"),
                     "context": os.environ.get("AGENT_CONFIGURATION_CONTEXT")})

    monkeypatch.setattr(application_footprints, "install", install)

    receivers.RealFootprints().install(
        home / "footprint", home / "apps", ("worktree-manager",), stage=False, deadline=1.0,
    )

    assert seen == [{"apps": ["planned"], "stage": False, "root": None, "context": None}]
    assert os.environ["WORKTREE_MANAGER_ROOT"] == str(home / ".worktree-manager")


def test_activation_defers_what_undoing_a_failed_switch_cannot_stop(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    variables = {"AGENT_DISPATCH_DEFER_SUPERVISOR", "AGENT_BRIDGE_NO_ENSURE"}
    for variable in variables:
        monkeypatch.delenv(variable, raising=False)
    seen: dict[bool, Any] = {}
    monkeypatch.setattr(application_footprints, "plan", lambda *_a, **_k: ["planned"])

    def install(
        applications: list[str], *, stage: bool, deadline: float,
        activation: dict[str, dict[str, str]] | None = None,
    ) -> None:
        seen[stage] = (activation, {variable: os.environ.get(variable) for variable in variables})

    monkeypatch.setattr(application_footprints, "install", install)

    for stage in (True, False):
        receivers.RealFootprints().install(
            home / "footprint", home / "apps", ("agent-dispatch",), stage=stage, deadline=1.0,
        )

    # Scoped to each application's own activation: nothing else, nor anything
    # either leaves running (a coordinator, a later Bridge client), inherits one.
    assert seen[False] == ({
        "agent-dispatch": {"AGENT_DISPATCH_DEFER_SUPERVISOR": "1"},
        "agent-bridge": {"AGENT_BRIDGE_NO_ENSURE": "1"},
    }, dict.fromkeys(variables))
    assert seen[True] == (None, dict.fromkeys(variables))
    assert not variables & set(os.environ)


def staged_start(source: Path, *, deferring: bool) -> str:
    """Give a staged dispatch a wheel whose activation start does (or not) defer."""
    wheel = source / "wheels" / "agent_dispatch-0.3.0-py3-none-any.whl"
    wheel.parent.mkdir(parents=True, exist_ok=True)
    body = 'os.environ.get("AGENT_DISPATCH_DEFER_SUPERVISOR")\n' if deferring else "start()\n"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("agent_dispatch/source_start.py", body)
    return f"{wheel}!agent_dispatch/source_start.py"


def test_stage_refuses_a_footprint_whose_activation_would_start_supervisors(
    home: Path,
) -> None:
    dispatch_profile(home)
    undeferred: list[str] = []

    class Producing(FakeFootprints):
        def produce(
            self, home: Path, output: Path, deadline: float, *,
            running_apps: Sequence[str] = (),
        ) -> Path:
            undeferred.append(staged_start(output / "apps" / "agent-dispatch", deferring=False))
            return super().produce(home, output, deadline, running_apps=running_apps)

    world = World(home)
    world.start("agent-dispatch", "legacy")

    result = run(migration.apply, home, world.steps(Producing(home, DISPATCH)),
                 enumerator=world.enumerate)

    assert result["outcome"] != "applied", result
    error = result["error"]
    assert error.startswith("RuntimeError: stage refused")
    assert "activation-deferral-unsupported" in error
    assert json.dumps(undeferred[0])[1:-1] in error
    assert world.verbs == [] and world.side("agent-dispatch") == "legacy"
    assert migration.read_selector(home) == "legacy"


def test_plan_refuses_a_prepared_footprint_whose_activation_would_start_supervisors(
    home: Path,
) -> None:
    dispatch_profile(home)
    footprint = home.parent / "footprint"
    member = staged_start(footprint / "apps" / "agent-dispatch", deferring=False)
    world = World(home)
    steps = world.steps(FakeFootprints(home, DISPATCH), footprint)

    report = migration.plan(home, steps, enumerator=world.enumerate)

    refusal = next(
        r for r in report["refusals"] if r["reason"] == "activation-deferral-unsupported"
    )
    assert refusal["apps"] == {"agent-dispatch": [member]}

    staged_start(footprint / "apps" / "agent-dispatch", deferring=True)
    report = migration.plan(home, steps, enumerator=world.enumerate)
    assert "activation-deferral-unsupported" not in reasons(report)


def test_rollback_never_requires_the_legacy_applications_to_defer_activation(
    home: Path,
) -> None:
    dispatch_profile(home)
    world = World(home)
    world.start("agent-dispatch", "legacy")
    applied = run(migration.apply, home, world.steps(FakeFootprints(home, DISPATCH)),
                  enumerator=world.enumerate)
    assert applied["outcome"] == "applied", applied
    # The legacy applications a rollback returns to predate the deferral, as
    # does a footprint the operator passes again.
    staged_start(home / ".agent-dispatch" / "versions" / "0.2.0", deferring=False)
    footprint = home.parent / "footprint"
    staged_start(footprint / "apps" / "agent-dispatch", deferring=False)
    steps = world.steps(FakeFootprints(home, DISPATCH), footprint)

    report = migration.plan(home, steps, enumerator=world.enumerate)

    assert report["direction"] == migration.BACKWARD
    assert "activation-deferral-unsupported" not in reasons(report)
    rolled = run(migration.rollback, home, steps, enumerator=world.enumerate)
    assert rolled["outcome"] == "rolled-back", rolled
    assert world.side("agent-dispatch") == "legacy"


def test_an_empty_install_request_never_plans_every_published_application(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(application_footprints, "plan", lambda *_a, **_k: calls.append("plan"))
    monkeypatch.setattr(application_footprints, "install", lambda *_a, **_k: calls.append("install"))

    receivers.RealFootprints().install(home / "footprint", home / "apps", (), stage=True, deadline=1.0)

    assert calls == []


def test_setup_output_goes_to_the_log_never_the_result_stream(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(application_footprints, "plan", lambda *_a, **_k: ["planned"])

    def install(applications: list[str], *, stage: bool, deadline: float, **_options: Any) -> None:
        print("setup record")
        print("setup warning", file=sys.stderr)

    monkeypatch.setattr(application_footprints, "install", install)
    log = home / "migration" / "setup.log"

    receivers.RealFootprints().install(
        home / "footprint", home / "apps", ("worktree-manager",), stage=True, deadline=1.0,
        log=log,
    )

    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""
    text = log.read_text(encoding="utf-8")
    assert "setup record" in text and "setup warning" in text


def test_lifecycle_verbs_are_logged_with_their_exit_codes(tmp_path: Path) -> None:
    log = tmp_path / "services.log"
    env = dict(os.environ)

    assert receivers.run_logged(
        [sys.executable, "-c", "print('stopping'); raise SystemExit(3)"], env, 60, log,
    ) == 3
    assert receivers.run_logged([str(tmp_path / "missing-launcher")], env, 60, log) == 127
    assert receivers.run_logged(
        [sys.executable, "-c", "import time; print('before timeout', flush=True); time.sleep(30)"], env, 2, log,
    ) == 124
    text = log.read_text(encoding="utf-8")
    assert "stopping" in text
    assert "before timeout\n" in text
    assert text.count("$ ") == 3


def test_source_manager_runs_lifecycle_wrapper_without_importing_the_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    log = tmp_path / "services.log"
    python = getattr(sys, "_base_executable", None) or sys.executable
    available = subprocess.run(
        [python, "-I", "-S", "-c", "import importlib.util; assert not importlib.util.find_spec('worktree_manager')"],
        capture_output=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert available.returncode == 0, available.stderr
    monkeypatch.setattr(sys, "executable", python)
    env = {**os.environ, "PYTHONPATH": str(tmp_path / "untrusted-module-path")}
    command = [python, "-I", "-c", "print('lifecycle command ran'); raise SystemExit(4)"]
    assert receivers.run_logged(command, env, 15, log) == 4
    assert "lifecycle command ran" in log.read_text(encoding="utf-8")


@pytest.mark.skipif(os.name != "posix", reason="POSIX subprocess signal exit status")
@pytest.mark.parametrize("may_detach", [False, True])
def test_lifecycle_preserves_signal_and_ordinary_exit_status(tmp_path: Path, may_detach: bool) -> None:
    import signal

    log = tmp_path / "services.log"
    env = dict(os.environ)
    killed = [sys.executable, "-c", "import signal; signal.raise_signal(signal.SIGTERM)"]
    ordinary = [sys.executable, "-c", "print('lifecycle-signal:15'); raise SystemExit(241)"]
    assert receivers.run_logged(killed, env, 15, log, may_detach=may_detach) == -signal.SIGTERM
    assert receivers.run_logged(ordinary, env, 15, log, may_detach=may_detach) == 241
    assert "-> exit -15" in log.read_text(encoding="utf-8")


def test_lifecycle_timeout_retires_the_owned_helper(tmp_path: Path) -> None:
    from importlib import import_module

    psutil = import_module("psutil")
    log = tmp_path / "services.log"
    ready = tmp_path / "child"
    child = (
        "import os, sys, time; from pathlib import Path; "
        "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(8)"
    )
    parent = (
        "import subprocess, sys; "
        "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]]).wait()"
    )
    assert receivers.run_logged(
        [sys.executable, "-c", parent, child, str(ready)], dict(os.environ), 2, log,
    ) == 124
    pid = int(ready.read_text(encoding="utf-8"))
    try:
        assert psutil.Process(pid).status() == psutil.STATUS_ZOMBIE, "owned helper still running"
    except psutil.NoSuchProcess:
        pass
    assert "owned command settled" in log.read_text(encoding="utf-8")


def test_lifecycle_logging_retains_bounded_binary_output_without_failing(tmp_path: Path) -> None:
    from worktree_manager.footprint_migration_command import OUTPUT_BYTES

    log = tmp_path / "services.log"
    code = (
        "import sys; sys.stderr.buffer.write(bytes([255])); sys.stderr.buffer.flush(); "
        "sys.stdout.buffer.write(bytes([254]) + b'x' * (2 << 20))"
    )
    assert receivers.run_logged([sys.executable, "-c", code], dict(os.environ), 60, log) == 0
    result = log.read_bytes()
    assert b"\xff\xfe" in result and b"lifecycle output truncated" in result
    assert result.endswith(b"-> exit 0\n") and len(result) < OUTPUT_BYTES + 512


@pytest.mark.skipif(os.name != "posix", reason="fixture uses a separate POSIX session")
@pytest.mark.parametrize("timeout", [False, True])
def test_detached_lifecycle_output_remains_writable_after_wrapper_exit(tmp_path: Path, timeout: bool) -> None:
    import time

    log, ready, release, finished = (tmp_path / name for name in ("services.log", "ready", "release", "finished"))
    child = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "ready, release, finished = map(Path, sys.argv[1:])\n"
        "ready.touch()\n"
        "for _ in range(500):\n"
        "    if release.exists():\n"
        "        print('detached stdout', flush=True)\n"
        "        print('detached stderr', file=sys.stderr, flush=True)\n"
        "        finished.touch()\n"
        "        break\n"
        "    time.sleep(0.01)\n"
    )
    parent = (
        "import subprocess, sys, time; "
        "subprocess.Popen([sys.executable, '-c', *sys.argv[1:5]], start_new_session=True); "
        "time.sleep(float(sys.argv[5]))"
    )
    result = receivers.run_logged(
        [sys.executable, "-c", parent, child, str(ready), str(release), str(finished), "8" if timeout else "0"],
        dict(os.environ), 2 if timeout else 5, log, may_detach=True,
    )
    assert result == (124 if timeout else 0)
    release.touch()
    deadline = time.monotonic() + 3
    while not finished.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ready.exists() and finished.exists()
    observed = log.read_text(encoding="utf-8")
    assert {"detached stdout", "detached stderr"} <= set(observed.splitlines())
    assert not list(tmp_path.glob(".lifecycle-output-*"))


def test_lifecycle_cleanup_retry_never_relaunches_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from agent_procutil import owned_process

    calls: list[str] = []

    def retry(deadline: float) -> None:
        assert 0 < deadline - time.monotonic() <= 2.0
        calls.append("settle")

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        calls.append("launch")
        raise owned_process.OwnedCleanupError(None, cleanup_retry=retry)

    monkeypatch.setattr(owned_process, "run_installation_owned", refuse)
    log = tmp_path / "services.log"
    assert receivers.run_logged(["fixture-launcher"], {}, 60, log) == 127
    assert calls == ["launch", "settle"]
    assert "command result unavailable" in log.read_text(encoding="utf-8")


def test_log_write_failure_cannot_mask_unconfirmed_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil import owned_process
    from worktree_manager import footprint_migration_footprints as footprints

    log = tmp_path / "services.log"
    failure = owned_process.OwnedCleanupError(None)
    original = Path.open

    def broken_log(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == log:
            raise OSError("fixture log unavailable")
        return original(path, *args, **kwargs)

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        monkeypatch.setattr(Path, "open", broken_log)
        raise failure

    monkeypatch.setattr(owned_process, "run_installation_owned", refuse)
    with pytest.raises(owned_process.OwnedCleanupError) as raised:
        footprints.run_logged(["fixture-launcher"], {}, 60, log)
    assert raised.value is failure


def test_uncertain_cleanup_stops_migration_before_resume(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_procutil.owned_process import OwnedCleanupError

    monkeypatch.setenv("WSL_DISTRO_NAME", "Synthetic-Footprint-Test")
    dispatch_profile(home)
    world = World(home)
    world.start("agent-dispatch", "legacy")
    failure = OwnedCleanupError(None)
    calls: list[list[str]] = []

    def unsettled(argv: Sequence[str], _env: Mapping[str, str], _timeout: float, _log: Path) -> int:
        calls.append(list(argv))
        raise failure

    steps = receivers.ReceiverSteps(footprints=FakeFootprints(home, DISPATCH), runner=unsettled)
    result = run(migration.apply, home, steps, enumerator=world.enumerate)
    assert result["outcome"] == "failed"
    assert result["uncertain"] == result["resumeSkipped"] == "lifecycle-cleanup-unconfirmed"
    assert result["maintenance"]["released"] is False
    assert len(calls) == 1
    assert steps._lifecycle_cleanup is failure


def test_later_unsettled_stop_preserves_confirmed_quiesce_results(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil.owned_process import OwnedCleanupError

    legacy_profile(home)
    for app in ("agent-vault", "agent-dispatch"):
        install_launcher(home, app, f"legacy {app}\n")
    world = World(home)
    world.start("agent-vault", "legacy")
    world.start("agent-dispatch", "legacy")
    failure = OwnedCleanupError(None)
    steps = world.steps(FakeFootprints(home, {}))
    monkeypatch.setattr(
        steps, "_registrations",
        lambda _home: SimpleNamespace(hold=lambda *_args: {"held": ["fixture-owner"]}),
    )

    def run_verb(argv: Sequence[str], env: Mapping[str, str], timeout: float, log: Path) -> int:
        if argv[-1] == "stop":
            raise failure
        return world.runner(argv, env, timeout, log)

    steps.runner = run_verb
    context = migration.Context(
        migration_id="fixture", direction=migration.FORWARD, home=home,
        state=states.build_map(home), enumerator=world.enumerate,
    )
    with pytest.raises(OwnedCleanupError) as raised:
        migration._run(context, "quiesce", lambda: steps.quiesce(context))

    assert raised.value is failure
    result = context.steps[-1]["result"]
    assert result["stopped"] == ["agent-dispatch"]
    assert result["uncertain"] == ["agent-vault"]
    assert result["registrations"] == {"held": ["fixture-owner"]}
    assert context.uncertain == "lifecycle-cleanup-unconfirmed"
    assert world.side("agent-dispatch") is None


@pytest.mark.parametrize("verb", ["start", "installer-readiness"])
def test_uncertain_later_command_preserves_confirmed_recovery_results(home: Path, verb: str) -> None:
    from agent_procutil.owned_process import OwnedCleanupError

    for app in ("agent-vault", "agent-bridge"):
        install_launcher(home, app, f"legacy {app}\n")
    world = World(home)
    failure = OwnedCleanupError(None)
    calls: list[tuple[str, ...]] = []

    def run_verb(argv: Sequence[str], env: Mapping[str, str], timeout: float, log: Path) -> int:
        calls.append(tuple(argv))
        if argv[-1] == verb and any(Path(arg).stem == "agent-bridge" for arg in argv):
            raise failure
        return world.runner(argv, env, timeout, log)

    steps = receivers.ReceiverSteps(footprints=FakeFootprints(home, {}), runner=run_verb)
    context = migration.Context(
        migration_id="fixture", direction=migration.FORWARD, home=home,
        state=states.build_map(home),
    )
    with pytest.raises(OwnedCleanupError) as raised:
        migration._run(context, "keep", lambda: steps._attempt_start(
            context, ["agent-vault", "agent-bridge"], enclosing={"registrations": {"held": ["fixture"]}},
            earlier_failures=["another registration was not enabled"],
        ))

    assert raised.value is failure
    result = context.steps[-1]["result"]
    assert result["started"] == ["agent-vault"]
    assert result["registrations"] == {"held": ["fixture"]}
    assert result["failures"] == ["another registration was not enabled"]
    assert any("vault service restarts locked" in note for note in result["notes"])
    assert context.uncertain == "lifecycle-cleanup-unconfirmed"
    assert calls[-1][-1] == verb


def test_unsettled_overlay_refresh_preserves_deferred_start_evidence(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil.owned_process import OwnedCleanupError

    failure = OwnedCleanupError(None)

    def unsettled(*_args: Any) -> Any:
        raise failure

    steps = receivers.ReceiverSteps(footprints=FakeFootprints(home, {}), overlay_refresher=unsettled)
    monkeypatch.setattr(steps, "_attempt_start", lambda *_args, **_kwargs: (["agent-bridge"], [], []))
    context = migration.Context(
        migration_id="fixture", direction=migration.FORWARD, home=home,
        state=states.build_map(home),
    )
    with pytest.raises(OwnedCleanupError) as raised:
        migration._run(context, "restore-deferred", lambda: steps.restore_deferred(context, outgoing=False))

    assert raised.value is failure
    assert context.steps[-1]["result"]["started"] == ["agent-bridge"]
    assert context.uncertain == "lifecycle-cleanup-unconfirmed"


@pytest.mark.parametrize("phase", ["switch", "unswitch"])
def test_uncertain_post_switch_cleanup_leaves_rollback_discoverable(
    home: Path, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    from agent_procutil.owned_process import OwnedCleanupError

    monkeypatch.setenv("WSL_DISTRO_NAME", "Synthetic-Footprint-Test")
    dispatch_profile(home)
    world = World(home)
    world.start("agent-dispatch", "legacy")
    steps = world.steps(FakeFootprints(home, DISPATCH))

    def unsettled(context: migration.Context) -> Any:
        context.restart_options["agent-dispatch"] = ["--fixture-option"]
        context.uncertain = "lifecycle-cleanup-unconfirmed"
        raise OwnedCleanupError(None)

    monkeypatch.setattr(steps, phase, unsettled)
    if phase == "unswitch":
        monkeypatch.setattr(steps, "verify", lambda _context: [{"reason": "fixture"}])
    else:
        monkeypatch.setattr(steps, "unswitch", lambda _context: pytest.fail("unsettled command compensated"))

    result = run(migration.apply, home, steps, enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    assert selector(home) == "new\n"
    assert result["maintenance"]["held"] == "lifecycle-cleanup-unconfirmed"
    recorded = states.latest_applied(home)
    assert recorded is not None
    assert recorded["migrationId"] == result["migrationId"]
    assert recorded["state"] == "switched" and recorded["uncertainty"] == result["uncertain"]
    assert states.owed_starts(home, forward=False, current="rollback") == ["agent-dispatch"]
    assert states.owed_start_options(home, forward=False, current="rollback") == {
        "agent-dispatch": ("--fixture-option",),
    }


def test_uncertain_deferred_restore_enters_a_recovery_hold(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_procutil.owned_process import OwnedCleanupError

    monkeypatch.setenv("WSL_DISTRO_NAME", "Synthetic-Footprint-Test")
    context = migration.Context(
        migration_id="fixture", direction=migration.FORWARD, home=home,
        state=states.build_map(home), quiesced=True,
    )
    maintenance = migration.Maintenance(home, "fixture-owner", "test fixture")
    maintenance.enter(60)
    receipt = write(states.migration_dir(home, context.migration_id) / "receipt.json", '{"selector":"new"}')
    result: dict[str, Any] = {"outcome": "applied", "maintenance": maintenance.release(), "receipt": str(receipt)}

    def restore(_context: migration.Context, *, outgoing: bool) -> None:
        assert maintenance.token is None
        context.uncertain = "lifecycle-cleanup-unconfirmed"
        raise OwnedCleanupError(None)

    services.finish_deferred_restore(
        context, SimpleNamespace(restore_deferred=restore), result,
        lambda _context, _name, action: action(), maintenance=maintenance,
    )
    assert result["outcome"] == "failed"
    assert result["uncertain"] == result["maintenance"]["held"] == "lifecycle-cleanup-unconfirmed"
    assert result["maintenance"]["released"] is False
    assert maintenance.marker.is_file()
    assert json.loads(receipt.read_text("utf-8")) == {
        "selector": "new", "uncertainty": result["uncertain"],
        "restoreError": result["restoreError"], "recovery": result["recovery"],
    }
    assert maintenance.release()["released"] is True


def test_timed_out_start_reports_a_detached_service_without_replaying(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_profile(home)
    install_launcher(home, "agent-bridge", "legacy bridge launcher\n")
    calls: list[list[str]] = []

    def timeout(argv: Sequence[str], _env: Mapping[str, str], _timeout: float, log: Path) -> int:
        calls.append(list(argv))
        write(log, "synthetic timeout\n")
        return 124

    steps = receivers.ReceiverSteps(runner=timeout)
    daemon = ProcessInfo(4242, None, sys.executable, "python -m agent_bridge service start")
    assert services.service("agent-bridge").matches(daemon)
    monkeypatch.setattr(processes, "census", lambda *_args, **_kwargs: processes.Census((daemon,), ()))
    context = migration.Context(
        migration_id="timed-out-start", direction=migration.FORWARD, home=home,
        state=states.build_map(home),
    )
    started, failures, advice = steps._attempt_start(context, ("agent-bridge",), side="legacy")
    assert not started and not advice
    assert len(calls) == 1 and calls[0][-2:] == ["service", "start"]
    assert failures == ["agent-bridge start exited 124; selected-side service PIDs: 4242"]
    assert steps.started == ["agent-bridge"]
