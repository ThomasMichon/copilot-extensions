"""Footprint transition matrix (T2): retirement, overlap and duplicate-daemon logic with fakes."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, nullcontext
import json
from pathlib import Path
import sys
import threading
import time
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
    run.side_kinds = {"A": {name: kind}, "B": {name: kind}}
    run.deadline = time.monotonic() + 60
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
    # A private successor publishes one listening, fixture-private endpoint unless a test says otherwise.
    run.listeners, run.before, run.ports = set(), {}, []
    monkeypatch.setattr(run, "_scan", lambda root=None: [], raising=False)
    # A port-less version record must not count as a closed listener.
    endpoints = [SimpleNamespace(port=None, version=None), SimpleNamespace(port=5, version=None)]
    monkeypatch.setattr(conformance, "fixture_endpoints", lambda *args: endpoints)
    monkeypatch.setattr(guard, "port_open", lambda port: True)
    monkeypatch.setattr(guard, "private_endpoint_problems", lambda *args, **kwargs: [])
    return run


def test_move_proves_the_outgoing_service_retires(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _harness(tmp_path, monkeypatch)
    live = {"agent-dispatch-service": {11}}
    monkeypatch.setattr(run, "_current_pids", lambda app: live[app.name], raising=False)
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
    monkeypatch.setattr(guard, "pid_alive", lambda pid: pid in alive)
    original = run._install

    def install(*, stage: bool, applications: Any = None) -> None:
        original(stage=stage, applications=applications)
        live["agent-dispatch-service"] = after

    monkeypatch.setattr(run, "_install", install, raising=False)

    with pytest.raises(AssertionError, match=message.replace("[", r"\[").replace("]", r"\]")):
        run._move("B", staged=True)


def test_move_fails_when_the_private_successor_is_not_listening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _harness(tmp_path, monkeypatch)
    live = {"agent-dispatch-service": {11}}
    monkeypatch.setattr(run, "_current_pids", lambda app: live[app.name], raising=False)
    monkeypatch.setattr(guard, "pid_alive", lambda pid: pid in live["agent-dispatch-service"])
    monkeypatch.setattr(guard, "port_open", lambda port: False)
    original = run._install

    def install(*, stage: bool, applications: Any = None) -> None:
        original(stage=stage, applications=applications)
        live["agent-dispatch-service"] = {22}

    monkeypatch.setattr(run, "_install", install, raising=False)

    with pytest.raises(AssertionError, match=r"successor is not listening after activating B: \[5\]"):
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


class _Finished:
    """A first transition that completes synchronously when started."""

    def __init__(self, target: Any, daemon: bool) -> None:
        self.target = target

    def start(self) -> None:
        self.target()

    def is_alive(self) -> bool:
        return False

    def join(self, timeout: float | None = None) -> None:
        pass


def _overlap_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, routed: str) -> transition.Transition:
    run = _harness(tmp_path, monkeypatch, name="worktree-manager")
    run.recorder = conformance.Recorder()
    run.lifecycle_deadline = time.monotonic() + 5
    monkeypatch.setattr(run, "_live", lambda: {"worktree-manager": {11}}, raising=False)
    monkeypatch.setattr(run, "_remaining", lambda cap=None: 5.0, raising=False)
    monkeypatch.setattr(guard, "pid_alive", lambda pid: False)
    from worktree_manager import mux_daemon_cutover as cutover

    monkeypatch.setattr(cutover, "routed_endpoint", lambda root: SimpleNamespace(pid=22, version=routed))
    monkeypatch.setattr(threading, "Thread", _Finished)
    monkeypatch.setattr(run, "subscriber", lambda endpoint, root: nullcontext(), raising=False)
    return run


def test_overlap_is_refused_when_the_first_transition_already_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _overlap_harness(tmp_path, monkeypatch, routed="2.0")

    with pytest.raises(conformance.StepRefused, match="overlap not achieved"):
        run.overlap()


def test_overlap_fails_when_the_first_transition_never_reached_b(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A successful but no-op first installation leaves A routed; its live daemon must not count as overlap.
    run = _overlap_harness(tmp_path, monkeypatch, routed="1.0")
    monkeypatch.setattr(guard, "pid_alive", lambda pid: True)
    monkeypatch.setattr(run, "_install", lambda *, stage, applications=None: None, raising=False)

    with pytest.raises(AssertionError, match="without ever routing B 2.0"):
        run.overlap()

def test_a_duplicate_manager_daemon_fails_with_every_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _harness(tmp_path, monkeypatch, name="worktree-manager")
    monkeypatch.setattr(run, "_manager_daemons", lambda: {22: "new", 11: "legacy"}, raising=False)
    monkeypatch.setattr(guard, "wait_until", lambda check, **_: check())

    with pytest.raises(AssertionError, match=r"daemons \[11, 22\], expected only 22 \(duplicate daemon\)"):
        run._single_daemon(22, "legacy -> new", outgoing={11})
    assert run.seen == {11, 22}
    assert run.evidence["census"]["legacy -> new"] == {"expected": 22, "outgoing": [11], "daemons": [11, 22]}


@pytest.mark.parametrize("census", [{}, {11: "legacy"}])
def test_a_missing_successor_is_not_called_a_duplicate(
    census: dict[int, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _harness(tmp_path, monkeypatch, name="worktree-manager")
    monkeypatch.setattr(run, "_manager_daemons", lambda: census, raising=False)
    monkeypatch.setattr(guard, "wait_until", lambda check, **_: check())

    with pytest.raises(AssertionError, match=r"expected only 22 \(expected daemon missing\)"):
        run._single_daemon(22, "legacy -> new", outgoing={11})


def test_legacy_must_survive_staging_the_new_footprint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _harness(tmp_path, monkeypatch, name="worktree-manager")
    run.legacy_root = tmp_path / "legacy"
    run.legacy_endpoint = SimpleNamespace(client_host="127.0.0.1", port=5, version="L")
    monkeypatch.setattr(guard, "pid_alive", lambda pid: False)

    with pytest.raises(AssertionError, match=r"legacy Manager \[11\] exited before activation"):
        run._legacy_still_serving({11}, "after staging new")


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
    path = "apps/budget-guidance/runtime-source.json"
    assert calls == [("rev-list", "--first-parent", "-n", "1", "b" * 40, "--", path),
                     ("rev-list", "--first-parent", "-n", "1", "a" * 40 + "^", "--", path)]


def test_previous_main_searches_before_the_release_supplying_b(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Main's tip (t) did not change the app; B comes from release s, so A is the release before s.
    answers = {"t": "s" * 40, "s" * 40 + "^": "r" * 40}
    monkeypatch.setattr(transition, "git", lambda cwd, *args, **_: answers[args[4]])

    assert transition.previous_main(tmp_path, "t", "budget-guidance") == "r" * 40


def test_transition_requires_exactly_one_application(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="exactly one --app"):
        conformance.main(["transition", "--case", "update", "--app", "a", "--app", "b",
                          "--work-root", str(tmp_path / "w")])


def test_the_toolchain_source_reaches_both_sides_and_b_is_logged_before_a_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[tuple[str, str, str | None]] = []

    def compose(tree: Path, work: Path, apps: list[str], *, toolchain_source: str,
                main_ref: str | None = None, **_: Any) -> tuple[Path, object, str]:
        seen.append((work.name, toolchain_source, main_ref))
        if work.name == "a":
            raise conformance.StepRefused("produce skipped: A predates the option")
        return work / "footprint", object(), "built"

    monkeypatch.setattr(transition, "compose", compose)
    monkeypatch.setattr(transition, "git", lambda *args, **kwargs: "c" * 40)
    run = object.__new__(transition.Transition)
    run.args = argparse.Namespace(tree=str(tmp_path), main=False, commit="HEAD", cold_cache=False, a_main=None,
                                  b_footprint=None, toolchain_source="seasoned-public")
    run.sources, run.work, run.apps, run.case = {"A": None, "B": None}, tmp_path, ["budget-guidance"], "update"
    run.deadline, run.real_env = time.monotonic() + 60, {}

    with pytest.raises(conformance.StepRefused, match="A predates"):
        run.produce()
    # A candidate B updates from the current Main release, built with the same toolchain policy.
    assert seen == [("b", "seasoned-public", None), ("a", "seasoned-public", "c" * 40)]
    assert "produce: B built" in capsys.readouterr().out


def test_the_public_toolchain_is_refused_for_transitions_off_github_hosted_runners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("RUNNER_ENVIRONMENT", raising=False)
    work = tmp_path / "work"

    with pytest.raises(SystemExit, match="only for GitHub-hosted runners"):
        conformance.main(["transition", "--case", "update", "--app", "budget-guidance", "--work-root", str(work),
                          "--toolchain-source", "seasoned-public"])
    assert not work.exists()


def _defect_receipt(**changes: Any) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "case": "legacy", "apps": ["worktree-manager"], "verdict": "failed", "unsettled_native_cleanup": 0,
        "steps": [
            {"name": "legacy-start", "status": "passed", "detail": ""},
            {"name": "legacy-to-new", "status": "failed",
             "detail": "AssertionError: legacy -> new: fixture Manager daemons [11, 22], expected only 22 "
                       "(duplicate daemon)"},
            {"name": "new-to-legacy", "status": "skipped", "detail": "blocked by legacy-to-new"},
            {"name": "isolation-guard", "status": "passed", "detail": ""},
        ],
        "transition": {"census": {"legacy -> new": {"expected": 22, "outgoing": [11], "daemons": [11, 22]}}},
    }
    receipt.update(changes)
    return receipt


SAMPLE_DEFECT = 12345


@pytest.fixture
def sample_defect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transition, "KNOWN_DEFECTS", {
        ("legacy", "worktree-manager"): (SAMPLE_DEFECT, "legacy-to-new", "(duplicate daemon)", "legacy -> new"),
    })


@pytest.mark.usefixtures("sample_defect")
@pytest.mark.parametrize(("changes", "expected"), [
    ({}, SAMPLE_DEFECT),
    ({"case": "update"}, None),
    ({"apps": ["budget-guidance"]}, None),
    ({"verdict": "incomplete"}, None),
    ({"unsettled_native_cleanup": 1}, None),
    # The same step failing for another reason, or any second failure, is not the known defect.
    ({"steps": [{"name": "legacy-to-new", "status": "failed", "detail": "TimeoutError: never healthy"}]}, None),
    ({"steps": [*_defect_receipt()["steps"], {"name": "residual", "status": "failed", "detail": "pid 11"}]}, None),
    ({"steps": [*_defect_receipt()["steps"], {"name": "native-cleanup", "status": "refused", "detail": "x"}]},
     None),
    # The marker alone is not evidence: the census must show the outgoing daemon beside its successor.
    ({"transition": {}}, None),
])
def test_only_the_exact_open_defect_shape_is_reported_against_its_issue(
    changes: dict[str, Any], expected: int | None, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert transition.known_defect(_defect_receipt(**changes)) == expected
    receipt = tmp_path / "receipt.json"
    receipt.write_text(json.dumps(_defect_receipt(**changes)), encoding="utf-8")
    assert conformance.main(["known-defect", "--receipt", str(receipt)]) == (0 if expected else 1)
    assert capsys.readouterr().out.strip() == (str(expected) if expected else "")


@pytest.mark.usefixtures("sample_defect")
@pytest.mark.parametrize(("census", "expected"), [
    ({22: "new", 11: "legacy"}, SAMPLE_DEFECT),
    # Losing service is not the duplicate-daemon defect, nor is a daemon other than the outgoing one.
    ({}, None),
    ({11: "legacy"}, None),
    ({22: "new", 11: "legacy", 33: "new"}, None),
])
def test_only_the_outgoing_daemon_beside_its_successor_is_the_known_defect(
    census: dict[int, str], expected: int | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _harness(tmp_path, monkeypatch, name="worktree-manager")
    monkeypatch.setattr(run, "_manager_daemons", lambda: census, raising=False)
    monkeypatch.setattr(guard, "wait_until", lambda check, **_: check())
    with pytest.raises(AssertionError) as failure:
        run._single_daemon(22, "legacy -> new", outgoing={11})

    receipt = _defect_receipt(transition=json.loads(json.dumps(run.evidence)))
    receipt["steps"][1]["detail"] = f"AssertionError: {failure.value}"
    assert transition.known_defect(receipt) == expected


def test_a_service_introduced_by_b_is_checked_as_a_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A command-only A must not let B's new service skip its liveness checks.
    run = _harness(tmp_path, monkeypatch, kind="command-only")
    run.side_kinds["B"] = {"agent-dispatch-service": "private"}
    monkeypatch.setattr(run, "_current_pids", lambda app: set(), raising=False)

    with pytest.raises(AssertionError, match="no live service after activating B"):
        run._move("B", staged=True)


def test_gate_refuses_an_unrouted_service_on_either_side(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _harness(tmp_path, monkeypatch, kind="command-only")
    run.side_kinds["B"] = {"agent-dispatch-service": "unrouted"}

    with pytest.raises(conformance.StepRefused, match="B: agent-dispatch-service declares a service"):
        run.gate()


def test_retirement_waits_stop_at_the_run_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _harness(tmp_path, monkeypatch)
    monkeypatch.setattr(transition, "RETIRE_SECONDS", 60.0)
    monkeypatch.setattr(guard, "pid_alive", lambda pid: True)
    run.deadline = time.monotonic() + 0.5

    started = time.monotonic()
    assert run._retired({11}) == [11]
    assert time.monotonic() - started < 5


def test_held_subscriber_fails_when_renewal_fails_while_its_daemon_lives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from work_coalescing_singleton import client
    from worktree_manager import mux_serving_observation

    monkeypatch.setattr(mux_serving_observation, "_existing_token", lambda root: ("token", None))
    calls: list[int] = []

    def subscribe(*args: Any) -> None:
        calls.append(1)
        if len(calls) > 1:
            raise ConnectionResetError("renewal refused")

    monkeypatch.setattr(client, "subscribe", subscribe)
    monkeypatch.setattr(client, "release", lambda *args: None)
    monkeypatch.setattr(transition, "RENEW_SECONDS", 0.01)
    monkeypatch.setattr(transition, "RETIRE_SECONDS", 0.1)
    endpoint = SimpleNamespace(client_host="127.0.0.1", port=1, pid=7)
    alive = {7}
    monkeypatch.setattr(guard, "pid_alive", lambda pid: pid in alive)

    with pytest.raises(RuntimeError, match="renewal refused"), transition.held_subscriber(endpoint, tmp_path):
        guard.wait_until(lambda: len(calls) > 1, timeout=5, interval=0.01)
    alive.clear()
    calls.clear()
    with transition.held_subscriber(endpoint, tmp_path):
        guard.wait_until(lambda: len(calls) > 1, timeout=5, interval=0.01)