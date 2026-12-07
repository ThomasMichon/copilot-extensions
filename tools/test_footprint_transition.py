"""Footprint transition matrix (T2): retirement, overlap and duplicate-daemon logic with fakes."""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from typing import Any

import pytest

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import footprint_conformance as conformance  # noqa: E402
import footprint_conformance_guard as guard  # noqa: E402
import footprint_transition as transition  # noqa: E402

conformance.bootstrap_paths()


def _app(name: str, version: str, root: Path) -> SimpleNamespace:
    return SimpleNamespace(name=name, version=version, root=root, slot=root / "versions" / version,
                           declaration_name="application.json")


def _harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, name: str = "agent-dispatch-service",
             kind: str = "private") -> transition.Transition:
    run = object.__new__(transition.Transition)
    root = tmp_path / name
    root.mkdir()
    run.plans = {"A": (_app(name, "1.0", root),), "B": (_app(name, "2.0", root),)}
    run.applications = run.plans["A"]
    run.kinds = {name: kind}
    run.pids, run.seen, run.evidence = {}, set(), {}
    run.subscribers = ExitStack()
    run.own = set()
    installs: list[tuple[bool, str]] = []

    def install(*, stage: bool, applications: Any = None) -> None:
        installs.append((stage, (applications or run.applications)[0].version))
        if not stage:
            (root / "current-version").write_text((applications or run.applications)[0].version)

    monkeypatch.setattr(run, "_install", install, raising=False)
    monkeypatch.setattr(transition, "RETIRE_SECONDS", 0.1)
    return run


def test_move_proves_the_outgoing_service_retires(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _harness(tmp_path, monkeypatch)
    live = {"agent-dispatch-service": {11}}
    monkeypatch.setattr(run, "_current_pids", lambda app: live[app.name], raising=False)
    monkeypatch.setattr(conformance, "fixture_endpoints", lambda *args: [])
    alive = {11}
    monkeypatch.setattr(guard, "pid_alive", lambda pid: pid in alive)

    def install(*, stage: bool, applications: Any = None) -> None:
        if not stage:
            (tmp_path / "agent-dispatch-service" / "current-version").write_text("2.0")
            live["agent-dispatch-service"] = {22}
            alive.clear()
            alive.add(22)

    monkeypatch.setattr(run, "_install", install, raising=False)

    note = run._move("B", staged=True)

    assert "[11] -> [22] healthy, outgoing retired" in note
    assert run.pids == {"agent-dispatch-service": {22}} and run.seen == {11, 22}


@pytest.mark.parametrize(("after", "alive", "message"), [
    ({11}, {11}, "outgoing process [11] still serves B"),
    ({22}, {11, 22}, "outgoing [11] still alive"),
])
def test_move_fails_when_the_outgoing_service_keeps_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: set[int], alive: set[int], message: str,
) -> None:
    run = _harness(tmp_path, monkeypatch)
    live = {"agent-dispatch-service": {11}}
    monkeypatch.setattr(run, "_current_pids", lambda app: live[app.name], raising=False)
    monkeypatch.setattr(conformance, "fixture_endpoints", lambda *args: [])
    monkeypatch.setattr(guard, "pid_alive", lambda pid: pid in alive)
    original = run._install

    def install(*, stage: bool, applications: Any = None) -> None:
        original(stage=stage, applications=applications)
        live["agent-dispatch-service"] = after

    monkeypatch.setattr(run, "_install", install, raising=False)

    with pytest.raises(AssertionError, match=message.replace("[", r"\[").replace("]", r"\]")):
        run._move("B", staged=True)


def test_move_refuses_a_selection_that_did_not_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _harness(tmp_path, monkeypatch, name="budget-guidance", kind="command-only")
    monkeypatch.setattr(run, "_install", lambda *, stage, applications=None: None, raising=False)

    with pytest.raises(AssertionError, match="expected B"):
        run._move("B", staged=False)


def test_staging_b_must_leave_a_selected_and_serving(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _harness(tmp_path, monkeypatch)
    (tmp_path / "agent-dispatch-service" / "current-version").write_text("1.0")
    slot = run.plans["B"][0].slot
    serving = iter([{11}, {12}])
    monkeypatch.setattr(run, "_current_pids", lambda app: next(serving), raising=False)

    def stage(*, stage: bool, applications: Any = None) -> None:
        slot.mkdir(parents=True)
        (slot / "application.json").write_text("{}")

    monkeypatch.setattr(run, "_install", stage, raising=False)

    with pytest.raises(AssertionError, match="staging B disturbed A's services"):
        run.stage_b()


def test_overlap_is_refused_when_the_first_transition_already_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _harness(tmp_path, monkeypatch, name="worktree-manager")
    monkeypatch.setattr(run, "_live", lambda: {"worktree-manager": {11}}, raising=False)
    monkeypatch.setattr(run, "_remaining", lambda cap=None: 5.0, raising=False)
    monkeypatch.setattr(guard, "pid_alive", lambda pid: False)
    from worktree_manager import mux_daemon_cutover as cutover

    monkeypatch.setattr(cutover, "routed_endpoint", lambda root: SimpleNamespace(pid=22, version="2.0"))

    class Finished:
        def __init__(self, target: Any, daemon: bool) -> None:
            self.target = target

        def start(self) -> None:
            self.target()

        def is_alive(self) -> bool:
            return False

        def join(self, timeout: float | None = None) -> None:
            pass

    monkeypatch.setattr(threading, "Thread", Finished)

    with pytest.raises(conformance.StepRefused, match="overlap not achieved"):
        run.overlap()


def test_a_duplicate_manager_daemon_fails_with_every_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _harness(tmp_path, monkeypatch, name="worktree-manager")
    monkeypatch.setattr(run, "_manager_daemons", lambda: {22: "new", 11: "legacy"}, raising=False)
    monkeypatch.setattr(guard, "wait_until", lambda check, **_: check())

    with pytest.raises(AssertionError, match=r"daemons \[11, 22\], expected only 22 \(duplicate daemon\)"):
        run._single_daemon(22, "legacy -> new")
    assert run.seen == {11, 22}


def test_manager_daemon_command_lines_are_recognised() -> None:
    assert transition.is_manager_daemon('"C:\\f\\python.exe" -m worktree_manager mux-daemon --root "C:\\f" run')
    assert not transition.is_manager_daemon("python -m worktree_manager mux-daemon ensure")


def test_held_subscriber_tolerates_release_only_after_its_daemon_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from work_coalescing_singleton import client
    from worktree_manager import mux_serving_observation

    monkeypatch.setattr(mux_serving_observation, "_existing_token", lambda root: ("token", None))
    monkeypatch.setattr(client, "subscribe", lambda *args: None)

    def release(*args: Any) -> None:
        raise ConnectionRefusedError("gone")

    monkeypatch.setattr(client, "release", release)
    endpoint = SimpleNamespace(client_host="127.0.0.1", port=1, pid=7)
    alive = {7}
    monkeypatch.setattr(guard, "pid_alive", lambda pid: pid in alive)

    monkeypatch.setattr(transition, "RETIRE_SECONDS", 0.1)
    with pytest.raises(RuntimeError, match="while it was alive"), transition.held_subscriber(endpoint, tmp_path):
        pass
    alive.clear()
    with transition.held_subscriber(endpoint, tmp_path):
        pass


def test_previous_main_is_the_last_release_that_changed_the_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []
    def git(cwd: Path, *args: str, **_: Any) -> str:
        calls.append(args)
        return "a" * 40

    monkeypatch.setattr(transition, "git", git)

    assert transition.previous_main(tmp_path, "b" * 40, "budget-guidance") == "a" * 40
    assert calls == [("rev-list", "--first-parent", "-n", "1", "b" * 40 + "^", "--",
                      "apps/budget-guidance/runtime-source.json")]


def test_transition_requires_exactly_one_application(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="exactly one --app"):
        conformance.main(["transition", "--case", "update", "--app", "a", "--app", "b",
                          "--work-root", str(tmp_path / "w")])
