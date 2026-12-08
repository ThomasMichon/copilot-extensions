"""footprint migrate's real receivers: stage, quiesce, switch, undo and rollback.

Every test runs in an isolated HOME with a fake footprint producer, a recorded
lifecycle runner and a fake process table, so no real launcher, service or
process is touched.
"""
from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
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
from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_detach as detaching
from worktree_manager import footprint_migration_processes as processes
from worktree_manager import footprint_migration_receivers as receivers
from worktree_manager import footprint_migration_services as services
from worktree_manager import footprint_migration_sessions as sessions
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

    def produce(self, home: Path, output: Path, deadline: float) -> Path:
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
        self._next = 70000
        self.python = str(home.parent / "uv" / "python" / "python.exe")
        # ``agent-worktrees list --mux-details`` rows of the demo project's hosted sessions.
        self.hosted: list[dict[str, Any]] = []
        # Whether maintenance was held, per ``agent-worktrees`` call.
        self.held: list[bool] = []
        # ``agent-worktrees`` replies by "<verb> <worktree>", and whether each call was durable.
        self.replies: dict[str, Any] = {}
        self.durable: list[bool] = []
        # Each worktree's head when embody resolves it (by default its recorded last
        # session); embody refuses another ``--expect-head`` as agent-worktrees does.
        self.heads: dict[str, str | None] = {}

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
                f"{root / 'versions' / '0.2.0' / 'Lib' / 'site-packages'} --foreground --persistent"
            )
            exe = self.python
        elif app == "worktree-manager":
            exe = str(root / "versions" / "1.0" / "Scripts" / "python.exe")
            cmdline = f'"{exe}" -m worktree_manager mux-daemon run'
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

    def capture(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float, log: Path, *,
        durable: bool = False,
    ) -> tuple[int, str]:
        """An ``agent-worktrees`` call: list, stop or relaunch a hosted session."""
        bin_dir = services.bin_dir(self.home)
        index = next(i for i, arg in enumerate(argv) if Path(arg).parent == bin_dir)
        arguments = tuple(argv[index + 1:])
        side = Path(argv[index]).read_text(encoding="utf-8").split()[0]
        held = (self.home / ".copilot-extensions" / "maintenance").exists()
        self.verbs.append(("agent-worktrees", arguments, side))
        self.held.append(held)
        self.durable.append(durable)
        verb = arguments[2]
        worktree = arguments[4] if verb == "embody" else arguments[3]
        code = self.failures.get(("agent-worktrees", f"{verb} {worktree}"), 0)
        if verb == "list":
            reply: Any = {"worktrees": self.hosted}
        elif verb == "restart":
            reply = {"ok": code == 0, "method": "graceful", "had_session": True}
        else:
            recorded = next((row.get("last_session_id") for row in self.hosted
                             if row["id"] == worktree), None)
            head = self.heads.get(worktree, recorded)
            reply = {"ok": code == 0, "created": True, "session": f"wt-{worktree}",
                     "resume_session": head}
            expected = arguments[arguments.index("--expect-head") + 1]
            if code == 0 and expected != head:
                code, reply = 3, {"ok": False, "code": "head-changed", "error": (
                    f"embody would resume head session {head}, not the expected head "
                    f"{expected}; nothing was started")}
        return code, json.dumps(self.replies.get(f"{verb} {worktree}", reply))

    def retire(self, root: Path) -> dict[str, Any]:
        # The real guard: in this isolated profile no daemon routes, so a hand-off made
        # under its footprint's selection finds no other daemon, and one made under the
        # other footprint's selection is refused as not-selected.
        self.retired.append(root)
        outcome = mux_footprint_handoff.retire_outgoing(root)
        self.outcomes.append(outcome["outcome"])
        return outcome

    def steps(
        self, footprints: FakeFootprints, footprint: Path | None = None,
    ) -> receivers.ReceiverSteps:
        return receivers.ReceiverSteps(
            footprint=footprint, footprints=footprints, runner=self.runner, retire=self.retire,
            capture=self.capture,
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


WORKTREES = {"agent-worktrees": ("1.0", ("agent-worktrees",))}
LIST = ("--project", "demo", "list", "--json", "--mux-details")


def restart(worktree: str) -> tuple[str, ...]:
    return ("--project", "demo", "restart", worktree, "--json", "--settle-timeout", "60")


def embody(worktree: str, head: str, *seed: str) -> tuple[str, ...]:
    return ("--project", "demo", "embody", "--worktree-id", worktree, "--resume-head",
            "--expect-head", head, "--verify-timeout", "30", "--json", *seed)


def hosted_world(home: Path) -> World:
    """The demo project hosts this session (``abc``) and another (``def``)."""
    dispatch_profile(home)
    write(home / ".agent-worktrees" / "current-version", "1.0\n")
    install_launcher(home, "agent-worktrees", "legacy agent-worktrees\n")
    world = World(home)
    world.start("agent-dispatch", "legacy")
    world.hosted = [
        {"id": "abc", "path": "/w/abc", "mux_session": "wt-abc",
         "last_session_id": "session-1", "live_session_ids": ["session-1"]},
        {"id": "def", "path": "/w/def", "mux_session": "wt-def", "last_session_id": "other",
         "live_session_ids": ["other"]},
        {"id": "idle", "path": "/w/idle", "mux_session": None, "last_session_id": "gone"},
    ]
    return world


def test_hosted_sessions_stop_first_and_resume_through_the_selected_footprint(
    home: Path,
) -> None:
    world = hosted_world(home)
    footprints = FakeFootprints(home, {**DISPATCH, **WORKTREES})

    applied = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert applied["outcome"] == "applied", applied
    seed = ("--seed", sessions.seed(applied["migrationId"], "applied"))
    # Stopped by the outgoing footprint before its services, the invoking session
    # last; relaunched by the selected one once maintenance is released, each only
    # while its head is still the conversation it hosted.
    assert world.verbs == [
        ("agent-worktrees", LIST, "legacy"),
        ("agent-worktrees", restart("def"), "legacy"),
        ("agent-worktrees", restart("abc"), "legacy"),
        ("agent-dispatch", ("_stop-coordinator",), "legacy"),
        ("agent-dispatch", ("_ensure-coordinator",), "new"),
        ("agent-worktrees", embody("def", "other"), "new"),
        ("agent-worktrees", embody("abc", "session-1", *seed), "new"),
    ]
    assert world.held == [True, True, True, False, False]
    recorded = json.loads(sessions.record_path(
        states.migration_dir(home, applied["migrationId"])).read_text(encoding="utf-8"))
    assert [(entry["worktreeId"], entry["sessionId"], entry["head"], entry["invoker"])
            for entry in recorded["sessions"]] == [
        ("def", "other", "other", False), ("abc", "session-1", "session-1", True),
    ]
    assert [entry["ok"] for entry in recorded["stopped"]] == [True, True]
    relaunched = next(step["result"] for step in applied["steps"] if step["step"] == "relaunch")
    assert [entry["worktreeId"] for entry in relaunched["relaunched"]] == ["def", "abc"]

    world.verbs.clear()
    rolled = run(migration.rollback, home, world.steps(footprints), enumerator=world.enumerate)

    assert rolled["outcome"] == "rolled-back", rolled
    assert [(arguments[2], side) for app, arguments, side in world.verbs
            if app == "agent-worktrees"] == [
        ("list", "new"), ("restart", "new"), ("restart", "new"),
        ("embody", "legacy"), ("embody", "legacy"),
    ]


def test_a_session_that_does_not_stop_or_relaunch_is_reported_with_its_resume(
    home: Path,
) -> None:
    world = hosted_world(home)
    world.failures[("agent-worktrees", "restart def")] = 1
    world.failures[("agent-worktrees", "embody abc")] = 3
    footprints = FakeFootprints(home, {**DISPATCH, **WORKTREES})

    applied = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    # The drain, not the stop, decides whether state is still being written.
    assert applied["outcome"] == "applied", applied
    quiesced = next(step["result"] for step in applied["steps"] if step["step"] == "quiesce")
    assert quiesced["sessions"]["stopped"] == ["abc"]
    assert quiesced["sessions"]["errors"] == ["def: restart exited 1"]
    # Its stop was not confirmed: embody resumes its head only once it is not live.
    assert ("agent-worktrees", embody("def", "other"), "new") in world.verbs
    manual = ("agent-worktrees --project demo embody --worktree-id abc --resume-head "
              "--expect-head session-1")
    assert manual in applied["relaunchError"]
    step = next(step for step in applied["steps"] if step["step"] == "relaunch")
    assert step["result"]["failed"][0]["manual"] == manual
    assert [entry["worktreeId"] for entry in step["result"]["relaunched"]] == ["def"]


def test_a_stop_that_found_no_session_still_resumes_only_the_hosted_conversation(
    home: Path,
) -> None:
    world = hosted_world(home)
    # restart answers ok when it found nothing to stop, as when the multiplexer is
    # gone; that is not a confirmed stop, so the recorded conversation may still run.
    world.replies["restart def"] = {"ok": True, "method": "none", "had_session": False}
    footprints = FakeFootprints(home, {**DISPATCH, **WORKTREES})

    applied = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert applied["outcome"] == "applied", applied
    quiesced = next(step["result"] for step in applied["steps"] if step["step"] == "quiesce")
    assert quiesced["sessions"]["stopped"] == ["abc"]
    # Embody refuses def's head while it is live, and any head but the one it hosted.
    assert ("agent-worktrees", embody("def", "other"), "new") in world.verbs
    relaunched = next(step["result"] for step in applied["steps"] if step["step"] == "relaunch")
    assert [entry["stopConfirmed"] for entry in relaunched["relaunched"]] == [False, True]
    # Only the relaunches launch processes that must outlive the call.
    assert world.durable == [False, False, False, True, True]


def test_a_stop_that_may_still_run_stops_the_migration_and_keeps_sessions_stopped(
    home: Path,
) -> None:
    world = hosted_world(home)
    # restart's owned process tree could not be confirmed ended, even on a retry.
    world.failures[("agent-worktrees", "restart def")] = 125
    world.replies["restart def"] = None
    footprints = FakeFootprints(home, {**DISPATCH, **WORKTREES})

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    quiesce = next(step for step in result["steps"] if step["step"] == "quiesce")
    assert ("'agent-worktrees --project demo restart def' could not be confirmed ended "
            "and may still stop it") in quiesce["error"]
    assert quiesce["result"]["sessions"]["unsettled"] == ["def"]
    assert quiesce["result"]["sessions"]["stopped"] == ["abc"]
    # Stopped before any service, so nothing was stopped, copied or switched.
    assert world.side("agent-dispatch") == "legacy"
    assert not (home / ".copilot-extensions" / "apps" / "agent-dispatch" / "config.yaml").exists()
    assert result["maintenance"]["released"] is True
    # A stop still running could end a relaunched session: none is launched.
    assert (result["relaunchSkipped"], result["unsettledStops"]) == ("stop-unsettled", ["def"])
    assert not [arguments for app, arguments, _side in world.verbs
                if app == "agent-worktrees" and arguments[2] == "embody"]
    advice = " | ".join(detaching.summarize(result, "legacy")["advice"])
    assert "may still end a relaunched session" in advice and "process remains for def" in advice
    assert "embody --worktree-id abc --resume-head" in advice


def test_an_unrecorded_stop_result_still_keeps_an_unsettled_session_stopped(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = hosted_world(home)
    world.failures[("agent-worktrees", "restart def")] = 125
    world.replies["restart def"] = None
    footprints = FakeFootprints(home, {**DISPATCH, **WORKTREES})
    writes: list[int] = []
    write_record = sessions.write_record

    def failing_second_write(*args: Any, **kwargs: Any) -> None:
        writes.append(len(writes))
        if len(writes) == 2:
            raise OSError("disk full")
        write_record(*args, **kwargs)

    # Recording the stop results fails after the stops ran.
    monkeypatch.setattr(sessions, "write_record", failing_second_write)

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    quiesce = next(step for step in result["steps"] if step["step"] == "quiesce")
    assert "recording the session stops failed: disk full" in quiesce["error"]
    assert quiesce["result"]["sessions"]["unsettled"] == ["def"]
    assert world.side("agent-dispatch") == "legacy"
    # The retained stop could still end a relaunched session: none is launched.
    assert (result["relaunchSkipped"], result["unsettledStops"]) == ("stop-unsettled", ["def"])
    assert not [arguments for app, arguments, _side in world.verbs
                if app == "agent-worktrees" and arguments[2] == "embody"]


def test_a_list_that_may_still_run_stops_the_migration_before_any_stop(home: Path) -> None:
    world = hosted_world(home)
    # The list's process tree could not be confirmed ended: it may still write state.
    world.failures[("agent-worktrees", "list --json")] = 125
    world.replies["list --json"] = None
    footprints = FakeFootprints(home, {**DISPATCH, **WORKTREES})

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    quiesce = next(step for step in result["steps"] if step["step"] == "quiesce")
    assert "list' could not be confirmed ended and may still write project state" in quiesce["error"]
    assert quiesce["result"]["sessions"]["listUnsettled"] is True
    # Nothing was stopped, copied or switched, and maintenance was released.
    assert [arguments[2] for app, arguments, _side in world.verbs
            if app == "agent-worktrees"] == ["list"]
    assert world.side("agent-dispatch") == "legacy"
    assert not [verb for app, verb, _side in world.verbs if app == "agent-dispatch"]
    assert not (home / ".copilot-extensions" / "apps" / "agent-dispatch" / "config.yaml").exists()
    assert not (home / ".copilot-extensions" / "install-footprint").exists()
    assert result["maintenance"]["released"] is True


@pytest.mark.parametrize("head", ["newer", None])
def test_a_session_whose_head_moved_is_not_relaunched_without_its_profile(
    home: Path, head: str | None,
) -> None:
    world = hosted_world(home)
    # def's worktree head advanced past the conversation the migration stopped
    # before its relaunch, once maintenance was released.
    world.heads["def"] = head
    footprints = FakeFootprints(home, {**DISPATCH, **WORKTREES})

    applied = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert applied["outcome"] == "applied", applied
    # Embody checked the expected head under its launch admission and started nothing.
    assert [arguments for app, arguments, _side in world.verbs
            if app == "agent-worktrees" and arguments[2] == "embody"][0] == embody("def", "other")
    step = next(step for step in applied["steps"] if step["step"] == "relaunch")
    failed = step["result"]["failed"]
    assert [entry["worktreeId"] for entry in failed] == ["def"]
    assert "not the expected head other" in failed[0]["error"]
    assert [entry["worktreeId"] for entry in step["result"]["relaunched"]] == ["abc"]
    by_id = "agent-worktrees --project demo embody --worktree-id def --copilot-arg=--resume=other"
    assert failed[0]["manual"] == by_id
    assert by_id in " | ".join(detaching.summarize(applied, "new")["advice"])


def test_a_session_hosting_another_conversation_than_its_head_is_left_by_id(home: Path) -> None:
    world = hosted_world(home)
    # def's head is "other" while its live session lock names another conversation.
    world.hosted[1]["live_session_ids"] = ["running"]
    footprints = FakeFootprints(home, {**DISPATCH, **WORKTREES})

    applied = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert applied["outcome"] == "applied", applied
    assert [arguments[4] for app, arguments, _side in world.verbs
            if app == "agent-worktrees" and arguments[2] == "embody"] == ["abc"]
    step = next(step for step in applied["steps"] if step["step"] == "relaunch")
    failed = step["result"]["failed"]
    assert "the hosted conversation running is not the worktree's head (other)" in failed[0]["error"]
    assert failed[0]["manual"] == (
        "agent-worktrees --project demo embody --worktree-id def --copilot-arg=--resume=running"
    )


def test_a_failed_service_stop_keeps_the_stopped_sessions_and_resumes_them(home: Path) -> None:
    world = hosted_world(home)
    world.failures[("agent-dispatch", "_stop-coordinator")] = 3
    footprints = FakeFootprints(home, {**DISPATCH, **WORKTREES})

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    quiesce = next(step for step in result["steps"] if step["step"] == "quiesce")
    assert "agent-dispatch stop exited 3" in quiesce["error"]
    # The partial record keeps the sessions it stopped beside the services it did not.
    assert quiesce["result"]["stopped"] == []
    assert quiesce["result"]["sessions"]["stopped"] == ["def", "abc"]
    assert detaching.summarize(result, "legacy")["sessionsStopped"] == ["def", "abc"]
    assert [(arguments[2], arguments[4], side) for app, arguments, side in world.verbs
            if app == "agent-worktrees" and arguments[2] == "embody"] == [
        ("embody", "def", "legacy"), ("embody", "abc", "legacy"),
    ]
    assert world.held[-2:] == [False, False]


def test_sessions_stay_stopped_when_the_manager_is_not_handed_back(home: Path) -> None:
    world = hosted_world(home)
    write(home / ".worktree-manager" / "current-version", "1.0\n")
    install_launcher(home, "worktree-manager", "legacy worktree-manager\n")
    world.start("worktree-manager", "legacy")
    world.failures[("worktree-manager", "mux-daemon ensure")] = 1
    footprints = FakeFootprints(
        home, {**DISPATCH, **WORKTREES, "worktree-manager": ("2.0", ("worktree-manager",))},
        unactivated=("worktree-manager",),
    )

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    assert selector(home) == "legacy\n"
    assert "mux-daemon ensure exited 1" in result["handoffError"]
    # The incoming Manager daemon may still run, so no session is launched beside it.
    assert result["relaunchSkipped"] == "handoff-failed"
    assert not [arguments for app, arguments, _side in world.verbs
                if app == "agent-worktrees" and arguments[2] == "embody"]
    resumed = next(step["result"] for step in result["steps"] if step["step"] == "resume")
    assert resumed["started"] == ["agent-dispatch"]
    advice = " | ".join(detaching.summarize(result, "legacy")["advice"])
    assert "handing the Manager daemon back failed" in advice
    assert "embody --worktree-id abc --resume-head" in advice


@pytest.mark.parametrize("complete", [True, False])
def test_sessions_follow_keep_when_incoming_writers_outlive_unswitch(
    home: Path, complete: bool,
) -> None:
    world = hosted_world(home)
    write(home / ".agent-vault" / "current-version", "0.2.0\n")
    write(home / ".agent-vault" / "config.json", "{}\n")
    install_launcher(home, "agent-vault", "legacy agent-vault\n")
    world.start("agent-vault", "legacy")
    # The incoming vault acknowledges unswitch's stop but never exits.
    world.lingering[("agent-vault", "new")] = 10**6
    # The coordinator's first incoming start fails, so the switch is undone.
    world.once[("agent-dispatch", "_ensure-coordinator")] = 5
    plan = {**DISPATCH, **WORKTREES, "agent-vault": ("0.2.0", ("agent-vault",))}
    if not complete:
        plan["worktree-manager"] = ("2.0", ("worktree-manager",))
        write(home / ".worktree-manager" / "current-version", "1.0\n")
        install_launcher(home, "worktree-manager", "legacy worktree-manager\n")
    footprints = FakeFootprints(
        home, plan, unactivated=() if complete else ("worktree-manager",),
    )

    result = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert result["outcome"] == "failed", result
    assert "still running after their stop" in journal(result)["compensationError"]
    assert selector(home) == "new\n"
    # The incoming drain waits for the incoming writer only, never the stopped sessions.
    unswitch = next(step for step in result["steps"] if step["step"] == "unswitch")
    assert [holder["class"] for holder in unswitch["result"]["waitingFor"]] == ["service"]
    embodied = [(arguments[4], side) for app, arguments, side in world.verbs
                if app == "agent-worktrees" and arguments[2] == "embody"]
    if complete:
        # Keep made the incoming footprint whole, so the sessions resume through it.
        assert "relaunchSkipped" not in result
        assert embodied == [("def", "new"), ("abc", "new")]
        assert world.held[-2:] == [False, False]
    else:
        # The incoming Manager was never activated: keep cannot start the services.
        assert result["relaunchSkipped"] == "keep-failed"
        assert embodied == []
        advice = " | ".join(detaching.summarize(result, "new")["advice"])
        assert "embody --worktree-id abc --resume-head" in advice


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


def test_an_uncertain_selector_keeps_hosted_sessions_stopped_with_their_resumes(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = hosted_world(home)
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
        migration.apply, home, world.steps(FakeFootprints(home, {**DISPATCH, **WORKTREES})),
        enumerator=world.enumerate,
    )

    assert result["uncertain"] == "selector-uncertain", result
    # Neither footprint is known to be selected, so no session is launched through either.
    assert result["relaunchSkipped"] == "selector-uncertain"
    assert not [arguments for app, arguments, _side in world.verbs
                if app == "agent-worktrees" and arguments[2] == "embody"]
    resumes = [
        "agent-worktrees --project demo embody --worktree-id def --resume-head",
        "agent-worktrees --project demo embody --worktree-id abc --resume-head",
    ]
    recovery = result["recovery"]
    # After the recovery's service starts, in the order they were stopped.
    assert recovery.index("agent-dispatch _ensure-coordinator") < recovery.index(resumes[0])
    assert recovery.index(resumes[0]) < recovery.index(resumes[1])
    notice = json.loads(Path(result["maintenance"]["sidecar"]).read_text(encoding="utf-8"))
    assert resumes[1] in notice["summary"]
    summary = detaching.summarize(result, None)
    assert summary["advice"] == [recovery]
    assert summary["sessionsStopped"] == ["def", "abc"]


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
    # The pane's launch script runs from the project's launch-attempt directory.
    ("pwsh.exe", r'"pwsh.exe" -NoProfile -File C:\h\.demo-harness\worktrees\launch-attempts'
     r"\a1\a1.shell\launch-command.ps1 --startup-manifest C:\h\.agent-worktrees\pane-args"
     r"\aw-pane-a1.json", "hosted-session"),
    # A self-updated Copilot keeps running from its renamed image.
    (r"C:\h\.copilot\pkg\copilot.exe.old-4242-1", r'"C:\h\.copilot\pkg\copilot.exe" --yolo',
     "hosted-session"),
    (r"C:\h\.copilot\pkg\copilot.exe.old-4242-1", r'"C:\h\.copilot\pkg\copilot.exe" --resume=ab',
     "hosted-session"),
    ("python.exe", '"python.exe" -m agent_dispatch supervise --once', "dispatch-supervisor"),
    ("python.exe", '"python.exe" -m worktree_manager --project demo', "picker"),
    ("python.exe", '"python.exe" -m agent_worktrees list --json --current --stream --follow',
     "picker-streamer"),
    ("python.exe", r'"python.exe" C:\h\.agent-worktrees\runtime_launcher.py agent_worktrees '
     "status-monitor --passive", "status-monitor"),
    ("python.exe", '"python.exe" -m agent_bridge carrier --session one', "bridge-carrier"),
    ("python.exe", '"python.exe" -B -c "import runpy;runpy.run_module(\'agent_bridge\')" start',
     "bridge-daemon"),
    ("notepad.exe", r"notepad.exe C:\h\.agent-dispatch\notes.txt", "unclassified"),
    # Paths under ~/.copilot or ~/.copilot-extensions are not a Copilot session.
    ("python.exe", r'"python.exe" C:\h\.copilot-extensions\apps\x\run.py --resume', "unclassified"),
    ("python.exe", r'"python.exe" C:\h\.copilot\session-state\x.py --resume', "unclassified"),
])
def test_classify_names_the_receiver_or_operator_step(
    exe: str, cmdline: str, expected: str,
) -> None:
    record = services.classify(process(cmdline, exe))

    if record["class"] == "service":
        assert record["app"] == expected
        assert record["stop"][0] == expected
    else:
        assert record["class"] == expected
        assert record["advice"]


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

    def install(applications: list[str], *, stage: bool, deadline: float) -> None:
        seen.append({"apps": applications, "stage": stage,
                     "root": os.environ.get("WORKTREE_MANAGER_ROOT"),
                     "context": os.environ.get("AGENT_CONFIGURATION_CONTEXT")})

    monkeypatch.setattr(application_footprints, "install", install)

    receivers.RealFootprints().install(
        home / "footprint", home / "apps", ("worktree-manager",), stage=False, deadline=1.0,
    )

    assert seen == [{"apps": ["planned"], "stage": False, "root": None, "context": None}]
    assert os.environ["WORKTREE_MANAGER_ROOT"] == str(home / ".worktree-manager")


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

    def install(applications: list[str], *, stage: bool, deadline: float) -> None:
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
        [sys.executable, "-c", "import time; time.sleep(30)"], env, 0.5, log,
    ) == 124
    text = log.read_text(encoding="utf-8")
    assert "stopping" in text
    assert text.count("$ ") == 3
