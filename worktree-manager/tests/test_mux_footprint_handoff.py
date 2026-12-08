"""The mux daemon converges on one daemon across install footprints (#15681)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator

import pytest
from agent_procutil import no_window_kwargs
from test_mux_daemon_cutover_helper import _FakeMuxDaemon

from worktree_manager import mux_daemon
from worktree_manager import mux_daemon_cutover as mdc
from worktree_manager import mux_footprint_handoff as handoff
from worktree_manager.mux_file_lock import _try_lock_file_once, _unlock_file
from zdd.diagnostics import process_start_time
from zdd.process_exit import observe_original_exit

# Pids no real process holds; a fake peer's liveness comes only from the ``serving`` fixture.
LEGACY_PID = 999_901
NEW_PID = 999_902
INCOMING_PID = 999_903
Roots = dict[str, Path]  # footprint -> root
OTHER = {handoff.LEGACY: handoff.NEW, handoff.NEW: handoff.LEGACY}


class _Peer(_FakeMuxDaemon):
    """A fake daemon reporting its pid (and ``active`` when set) with injectable faults."""

    def __init__(self, pid: int, **kwargs: Any) -> None:
        super().__init__(pid, **kwargs)
        self.active: bool | None = None  # None: an older daemon that omits ``active``.
        self.reports_pid: int | None = None  # Set: another process now answers at this endpoint.
        self.reaped = True  # False: exited, but its start time stays readable until its parent reaps it.
        self.faults: dict[str, str] = {}  # kind -> "fail" (before effect) | "lose" (after effect)
        self.hooks: dict[str, Callable[[], object]] = {}  # kind -> callable run before handling

    def _compute(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        hook = self.hooks.pop(kind, None)
        if hook is not None:
            hook()
        fault = self.faults.pop(kind, None)
        if fault == "fail":
            raise RuntimeError(f"injected {kind} failure")
        result = super()._compute(kind, payload)
        if kind == mdc.health_kind():
            result["pid"] = self.pid if self.reports_pid is None else self.reports_pid
            if self.active is not None:
                result["active"] = self.active
        if fault == "lose":
            raise RuntimeError(f"injected lost {kind} response")
        return result


def _record() -> dict[str, Any] | None:
    path = handoff.coordination_dir() / handoff.RECORD_NAME
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _write_record(owner: dict[str, Any], peer: _Peer, footprint: str, *, owns_drain: bool | None = None) -> None:
    target = {"footprint": footprint, "pid": peer.pid, "birth": None, "host": "127.0.0.1", "port": peer.port}
    record: dict[str, Any] = {"owner": owner, "target": target}
    if owns_drain is not None:
        record["owns_drain"] = owns_drain
    (handoff.coordination_dir() / handoff.RECORD_NAME).write_text(json.dumps(record), encoding="utf-8")


def _dead_owner() -> dict[str, Any]:
    return {"pid": os.getpid(), "birth": "not-this-process"}


@pytest.fixture
def profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Roots:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    roots = handoff.footprint_roots()
    for root in roots.values():
        root.mkdir(parents=True)
    assert roots[handoff.LEGACY] == home / ".worktree-manager"
    assert roots[handoff.NEW] == home / ".copilot-extensions" / "apps" / "worktree-manager"
    return roots


def _select(value: str) -> None:
    selector = Path.home() / ".copilot-extensions" / "install-footprint"
    selector.parent.mkdir(parents=True, exist_ok=True)
    selector.write_text(value + "\n", encoding="utf-8")


class _Serving:
    """Start fake daemons routed as the active endpoint of a footprint root."""

    def __init__(self) -> None:
        self.peers: dict[int, _Peer] = {}

    def __call__(self, root: Path, pid: int) -> _Peer:
        daemon = _Peer(pid, token=mdc.load_or_create_control_token(root))
        port = mdc.pick_free_port()
        daemon.start(port)
        mdc.publish_route(port, root=root, pid=pid, version=daemon.generation)
        self.peers[pid] = daemon
        return daemon


@pytest.fixture
def serving(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Serving]:
    """A fake peer's liveness comes only from this fixture; real processes keep their native identity."""
    start = _Serving()
    observe = observe_original_exit

    def start_time(pid: int) -> str | None:
        peer = start.peers.get(pid)
        if peer is None:
            return process_start_time(pid)
        return f"birth-{pid}" if peer.alive or not peer.reaped else None

    def exited(pid: int, birth: str) -> bool:
        peer = start.peers.get(pid)
        if peer is None:
            return observe(pid, birth)
        return not peer.alive or birth != f"birth-{pid}"

    monkeypatch.setattr(handoff, "process_start_time", start_time)
    monkeypatch.setattr(handoff, "observe_original_exit", exited)
    monkeypatch.setattr(handoff, "_MY_BIRTH", [])
    yield start
    for daemon in start.peers.values():
        daemon.force_terminate()


@pytest.fixture
def force(monkeypatch: pytest.MonkeyPatch, serving: _Serving) -> SimpleNamespace:
    """Record identity probes and force-stops; ``proven=False`` models a stop that cannot be proven."""
    state = SimpleNamespace(calls=[], probes=[], proven=True, probe=None)

    def probe(pid: int, root: Path, *, timeout: float) -> bool:
        state.probes.append(timeout)
        if state.probe is not None:
            return bool(state.probe(timeout))
        return pid in serving.peers

    def terminate(pid: int, expected_start_time: str | None, *, exit_timeout: float | None = None) -> dict[str, Any]:
        state.calls.append((pid, expected_start_time))
        peer = serving.peers.get(pid)
        if not state.proven or peer is None or expected_start_time != f"birth-{pid}":
            return {"killed": False, "identity_verified": True}
        peer.force_terminate()
        return {"killed": True, "identity_verified": True, "exit_confirmed": True}

    monkeypatch.setattr(handoff, "_is_target_daemon", probe)
    monkeypatch.setattr(handoff, "terminate_pid_if_identity", terminate)
    return state


def _incoming(serving: _Serving, root: Path, *, active: bool | None = True) -> _Peer:
    """The selected footprint's own daemon, which the activation owner requires to be serving."""
    peer = serving(root, INCOMING_PID)
    peer.active = active
    return peer


def _runtime(root: Path) -> mux_daemon.MuxDaemonRuntime:
    return mux_daemon.MuxDaemonRuntime(root / "registry.json", root=root)


def _untouched(peer: _Peer) -> bool:
    return peer.alive and not peer.draining and not peer.shutdown_requested


def _settle(runtime: mux_daemon.MuxDaemonRuntime) -> None:
    """Wait for the resident check that ``sync`` started off the work loop."""
    worker = handoff._STATES[runtime].worker
    assert worker is not None
    worker.join(5.0)
    assert not worker.is_alive()


def test_the_selected_resident_never_retires_its_peer(profile: Roots, serving: _Serving) -> None:
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    runtime = _runtime(profile[handoff.NEW])

    assert handoff.check(runtime, resident=True, now=0.0) == "selected"
    assert handoff.check(runtime, resident=True, now=10.0) == "selected"
    time.sleep(0.1)
    assert _untouched(legacy) and _record() is None
    assert not runtime.retire_requested and runtime.accepting_requests()


@pytest.mark.parametrize("selected", [handoff.NEW, handoff.LEGACY])
def test_activation_retires_the_outgoing_daemon_gracefully(
    selected: str, profile: Roots, serving: _Serving, force: SimpleNamespace,
) -> None:
    _select(selected)
    outgoing = serving(profile[OTHER[selected]], LEGACY_PID)
    _incoming(serving, profile[selected])

    result = handoff.retire_outgoing(profile[selected])

    assert result == {"outcome": "retired", "pid": LEGACY_PID, "footprint": OTHER[selected]}
    assert outgoing.shutdown_requested and not outgoing.alive
    assert force.calls == [] and _record() is None


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length paths")
def test_an_extended_length_root_is_classified_as_its_footprint(
    profile: Roots, serving: _Serving, force: SimpleNamespace,
) -> None:
    # Installed new-footprint slots run from a \\?\-prefixed root (#15681 conformance).
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    _incoming(serving, profile[handoff.NEW])
    root = Path("\\\\?\\" + str(profile[handoff.NEW]))

    assert handoff.classify(root) == (handoff.NEW, profile[handoff.LEGACY])
    assert handoff.retire_outgoing(root)["outcome"] == "retired"
    assert not legacy.alive


@pytest.mark.parametrize("fault", ["busy", "lost-drain", "failed-shutdown"])
def test_an_outgoing_daemon_that_does_not_exit_is_force_stopped_by_identity(
    fault: str, profile: Roots, serving: _Serving, force: SimpleNamespace,
) -> None:
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    _incoming(serving, profile[handoff.NEW])
    if fault == "busy":
        legacy.busy.set()
    elif fault == "lost-drain":
        legacy.faults[mdc.drain_kind()] = "lose"
    else:
        legacy.faults[mdc.shutdown_kind()] = "fail"

    started = time.monotonic()
    result = handoff.retire_outgoing(profile[handoff.NEW], deadline_s=3.0)

    assert result["outcome"] == "force-stopped"
    assert time.monotonic() - started < 3.0
    assert not legacy.alive
    assert force.calls[0] == (LEGACY_PID, f"birth-{LEGACY_PID}")
    assert _record() is None


def test_an_unprovable_force_stop_is_reported_and_leaves_the_peer_serving(
    profile: Roots, serving: _Serving, force: SimpleNamespace,
) -> None:
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    _incoming(serving, profile[handoff.NEW])
    legacy.busy.set()
    force.proven = False

    result = handoff.retire_outgoing(profile[handoff.NEW], deadline_s=3.0)

    assert result["outcome"] == "cleanup-unproven"
    assert force.calls and legacy.alive and not legacy.draining
    assert _record() is None


@pytest.mark.parametrize("fault", [None, "busy"])
def test_an_exited_but_unreaped_outgoing_daemon_counts_as_gone(
    fault: str | None, profile: Roots, serving: _Serving, force: SimpleNamespace,
) -> None:
    # Its start time stays readable until its parent reaps it; only its exit proves it gone.
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    legacy.reaped = False
    _incoming(serving, profile[handoff.NEW])
    if fault == "busy":
        legacy.busy.set()

    result = handoff.retire_outgoing(profile[handoff.NEW], deadline_s=3.0)

    assert result["outcome"] == ("retired" if fault is None else "force-stopped")
    assert not legacy.alive and getattr(handoff, "process_start_time")(LEGACY_PID) == f"birth-{LEGACY_PID}"
    assert _record() is None


@pytest.mark.parametrize("case", ["idle", "busy", "unproven"])
def test_a_self_retiring_outgoing_daemon_is_retired_without_undoing_its_drain(
    case: str, profile: Roots, serving: _Serving, force: SimpleNamespace,
) -> None:
    # A draining daemon also reports inactive, but it is leaving rather than a passive successor.
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    legacy.draining = True
    legacy.active = False
    _incoming(serving, profile[handoff.NEW])
    if case != "idle":
        legacy.busy.set()
    force.proven = case != "unproven"

    result = handoff.retire_outgoing(profile[handoff.NEW], deadline_s=3.0)

    expected = {"idle": "retired", "busy": "force-stopped", "unproven": "cleanup-unproven"}[case]
    assert result == {"outcome": expected, "pid": LEGACY_PID, "footprint": handoff.LEGACY}
    assert legacy.draining and legacy.alive == (case == "unproven")
    assert _record() is None


@pytest.mark.parametrize("case", ["stale-route", "changed-under-lock"])
def test_a_peer_answering_as_another_process_is_never_retired(
    case: str, profile: Roots, serving: _Serving, force: SimpleNamespace,
) -> None:
    # A stale route whose port now belongs to another daemon must not receive the drain or shutdown.
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    incoming = _incoming(serving, profile[handoff.NEW])
    peers = [legacy]
    if case == "stale-route":
        successor = serving(profile[handoff.LEGACY], 999_904)
        assert successor.port is not None
        mdc.publish_route(successor.port, root=profile[handoff.LEGACY], pid=LEGACY_PID, version=legacy.generation)
        peers.append(successor)
    else:
        incoming.hooks[mdc.health_kind()] = lambda: setattr(legacy, "reports_pid", 999_904)

    result = handoff.retire_outgoing(profile[handoff.NEW], deadline_s=3.0)

    assert result == {"outcome": "other-mismatch", "pid": LEGACY_PID, "footprint": handoff.LEGACY}
    assert all(_untouched(peer) for peer in peers)
    assert force.calls == [] and _record() is None


@pytest.mark.parametrize("case", ["same", "older"])
def test_a_retry_restores_a_drain_an_interrupted_attempt_owned(
    case: str, profile: Roots, serving: _Serving, force: SimpleNamespace,
) -> None:
    # The earlier owner died mid-retirement; an unproven retry must not strand that drain.
    _select("new")
    older = serving(profile[handoff.LEGACY], 999_905) if case == "older" else None
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    drained = legacy if older is None else older
    drained.draining = True
    _write_record(_dead_owner(), drained, handoff.LEGACY)
    _incoming(serving, profile[handoff.NEW])
    legacy.busy.set()
    force.proven = False

    result = handoff.retire_outgoing(profile[handoff.NEW], deadline_s=3.0)

    assert result == {"outcome": "cleanup-unproven", "pid": LEGACY_PID, "footprint": handoff.LEGACY}
    assert legacy.alive and not legacy.draining
    assert older is None or _untouched(older)
    assert _record() is None


def test_a_peers_own_drain_survives_the_death_of_the_attempt_retiring_it(
    profile: Roots, serving: _Serving, force: SimpleNamespace,
) -> None:
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    legacy.draining = True
    legacy.active = False
    _incoming(serving, profile[handoff.NEW])
    legacy.busy.set()
    force.proven = False
    journal: dict[str, Any] = {}
    legacy.hooks[mdc.drain_kind()] = lambda: journal.update(_record() or {})

    assert handoff.retire_outgoing(profile[handoff.NEW], deadline_s=3.0)["outcome"] == "cleanup-unproven"
    assert journal["owns_drain"] is False
    # Model the attempt dying with its record left behind: a resident clears it without undraining.
    (handoff.coordination_dir() / handoff.RECORD_NAME).write_text(
        json.dumps({**journal, "owner": _dead_owner()}), encoding="utf-8",
    )

    assert handoff.check(_runtime(profile[handoff.NEW]), resident=True, now=0.0) == "selected"
    assert legacy.alive and legacy.draining
    assert _record() is None


def test_a_selector_reversal_during_the_drain_cancels_retirement(
    profile: Roots, serving: _Serving, force: SimpleNamespace,
) -> None:
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    _incoming(serving, profile[handoff.NEW])
    legacy.hooks[mdc.drain_kind()] = lambda: _select("legacy")

    assert handoff.retire_outgoing(profile[handoff.NEW])["outcome"] == "selection-changed"
    time.sleep(0.3)
    assert _untouched(legacy) and force.calls == [] and _record() is None


@pytest.mark.parametrize("incoming", ["delayed", "blocked", "absent", "omits-active"])
def test_activation_waits_for_its_own_daemon_to_serve_before_retiring(
    incoming: str, profile: Roots, serving: _Serving, force: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A published cutover stays passive until it holds the resident lease.
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    monkeypatch.setattr(handoff, "SERVING_WAIT_S", 1.0)
    if incoming != "absent":
        peer = _incoming(serving, profile[handoff.NEW], active=None if incoming == "omits-active" else False)
        if incoming == "delayed":
            timer = threading.Timer(0.3, lambda: setattr(peer, "active", True))
            timer.daemon = True
            timer.start()

    result = handoff.retire_outgoing(profile[handoff.NEW], deadline_s=5.0)

    if incoming == "delayed":
        assert result["outcome"] == "retired" and not legacy.alive
    else:
        assert result == {"outcome": "incoming-not-serving", "pid": LEGACY_PID, "footprint": handoff.LEGACY}
        assert _untouched(legacy) and force.calls == [] and _record() is None


def test_a_selector_reversal_during_the_identity_probe_cancels_the_force_stop(
    profile: Roots, serving: _Serving, force: SimpleNamespace,
) -> None:
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    _incoming(serving, profile[handoff.NEW])
    legacy.busy.set()

    def reverse(timeout: float) -> bool:
        _select("legacy")
        return True

    force.probe = reverse

    assert handoff.retire_outgoing(profile[handoff.NEW], deadline_s=3.0)["outcome"] == "selection-changed"
    legacy.busy.clear()
    assert force.probes and force.calls == []
    assert _untouched(legacy) and _record() is None


def test_slow_steps_stay_within_the_one_retirement_deadline(
    profile: Roots, serving: _Serving, force: SimpleNamespace,
) -> None:
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    _incoming(serving, profile[handoff.NEW])
    legacy.faults[mdc.drain_kind()] = "fail"

    def slow(timeout: float) -> bool:
        time.sleep(timeout)  # A native probe that uses its whole budget.
        return False

    force.probe = slow
    deadline_s = 2.0
    started = time.monotonic()

    result = handoff.retire_outgoing(profile[handoff.NEW], deadline_s=deadline_s)

    assert result["outcome"] == "cleanup-unproven"
    assert time.monotonic() - started < deadline_s + 0.5
    assert force.probes and max(force.probes) <= deadline_s - handoff._RESTORE_RESERVE_S
    assert force.calls == [] and _untouched(legacy) and _record() is None


@pytest.mark.parametrize("name", ["root", "a b root", "o'brien", "o'brien root"])
def test_the_identity_probe_matches_only_a_mux_daemon_bound_to_the_root(name: str, tmp_path: Path) -> None:
    root = tmp_path / name
    root.mkdir()
    child = subprocess.Popen([
        sys.executable, "-c", "import time;time.sleep(60)",
        "-m", "worktree_manager", "mux-daemon", "run", f"--root={root}",
    ], **no_window_kwargs())
    try:
        deadline = time.monotonic() + 10.0
        while not handoff._is_target_daemon(child.pid, root, timeout=15.0):
            assert time.monotonic() < deadline, "the probe never saw the mux-daemon command line"
            time.sleep(0.2)
        assert not handoff._is_target_daemon(child.pid, tmp_path / "other", timeout=15.0)
        assert not handoff._is_target_daemon(os.getpid(), root, timeout=15.0)
    finally:
        child.kill()
        child.wait(timeout=10)


def _procargs(argc: int, body: bytes) -> bytes:
    return argc.to_bytes(4, sys.byteorder, signed=True) + body


def test_a_procargs_payload_yields_the_exact_argv_and_never_the_environment() -> None:
    arguments = [b"python", b"--root=/a b root", b"o'brien"]
    body = b"/usr/bin/python3\0\0\0\0" + b"\0".join(arguments) + b"\0"

    assert handoff._procargs_argv(_procargs(3, body + b"HOME=/h\0PATH=/p\0")) == [
        "python", "--root=/a b root", "o'brien",
    ]
    assert handoff._procargs_argv(_procargs(3, body[:-1])) == []  # Truncated inside the last argument.
    assert handoff._procargs_argv(_procargs(4, body)) == []  # Fewer arguments than argc.
    assert handoff._procargs_argv(_procargs(0, body)) == []
    assert handoff._procargs_argv(_procargs(1, b"\0\0python\0")) == []  # No executable path.
    assert handoff._procargs_argv(b"\0\0") == []


@pytest.mark.parametrize("case", ["not-selected", "invalid-selector", "custom-root", "no-other"])
def test_activation_retirement_is_inert_outside_its_scope(
    case: str, profile: Roots, serving: _Serving, force: SimpleNamespace, tmp_path: Path,
) -> None:
    _select({"not-selected": "legacy", "invalid-selector": "both"}.get(case, "new"))
    legacy = None if case == "no-other" else serving(profile[handoff.LEGACY], LEGACY_PID)
    root = tmp_path / "custom" if case == "custom-root" else profile[handoff.NEW]
    root.mkdir(exist_ok=True)

    result = handoff.retire_outgoing(root)

    expected = {"invalid-selector": "not-selected", "custom-root": "not-applicable"}.get(case, case)
    assert result == {"outcome": expected}
    time.sleep(0.1)
    assert (legacy is None or _untouched(legacy)) and force.calls == []


@pytest.mark.parametrize("endpoint", ["reachable", "unreachable"])
def test_a_routed_pid_reused_by_a_later_process_is_never_retired(
    endpoint: str, profile: Roots, serving: _Serving, force: SimpleNamespace,
) -> None:
    # The route recorded another birth: its daemon exited and a later process now holds the pid.
    _select("new")
    replacement = serving(profile[handoff.LEGACY], LEGACY_PID)
    _incoming(serving, profile[handoff.NEW])
    route = mdc.routing_dir(profile[handoff.LEGACY]) / "active.json"
    table = json.loads(route.read_text(encoding="utf-8"))
    table["active"]["process_start_time"] = "17"
    if endpoint == "unreachable":
        table["active"]["port"] = mdc.pick_free_port()
    route.write_text(json.dumps(table), encoding="utf-8")

    assert handoff.retire_outgoing(profile[handoff.NEW], deadline_s=3.0) == {"outcome": "no-other"}
    time.sleep(0.1)
    assert _untouched(replacement) and force.calls == [] and _record() is None


def test_a_passive_peer_is_neither_retired_nor_trusted_as_serving(
    profile: Roots, serving: _Serving, force: SimpleNamespace,
) -> None:
    # A passive successor reports ready but rejects normal work.
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    legacy.active = False
    _select("new")
    assert handoff.retire_outgoing(profile[handoff.NEW]) == {
        "outcome": "other-passive", "pid": LEGACY_PID, "footprint": handoff.LEGACY,
    }
    _select("legacy")
    runtime = _runtime(profile[handoff.NEW])

    assert handoff.check(runtime, resident=True, now=0.0) == "no-other"
    assert handoff.check(runtime, resident=True, now=10.0) == "no-other"
    assert _untouched(legacy) and force.calls == [] and _record() is None
    assert not runtime.retire_requested and runtime.accepting_requests()


def test_checks_from_both_footprints_are_serialized(
    profile: Roots, serving: _Serving, force: SimpleNamespace,
) -> None:
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    _incoming(serving, profile[handoff.NEW])
    runtime = _runtime(profile[handoff.LEGACY])
    with open(handoff.coordination_dir() / handoff.LOCK_NAME, "a+b") as held:
        assert _try_lock_file_once(held)  # Another check is in progress.
        try:
            assert handoff.retire_outgoing(profile[handoff.NEW], deadline_s=0.6)["outcome"] == "busy"
            assert handoff.check(runtime, resident=True, now=0.0) == "busy"
        finally:
            _unlock_file(held)
    assert _untouched(legacy) and _record() is None
    assert handoff.retire_outgoing(profile[handoff.NEW])["outcome"] == "retired"


def test_a_drain_orphaned_by_a_vanished_owner_is_restored_by_a_resident(
    profile: Roots, serving: _Serving,
) -> None:
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    legacy.draining = True
    _write_record(_dead_owner(), legacy, handoff.LEGACY)
    runtime = _runtime(profile[handoff.NEW])

    assert handoff.check(runtime, resident=True, now=0.0) == "restored-other"
    assert _untouched(legacy) and _record() is None


def test_an_owner_that_exited_but_is_not_yet_reaped_has_vanished(profile: Roots, serving: _Serving) -> None:
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    legacy.draining = True
    child = subprocess.Popen([sys.executable, "-c", "pass"], **no_window_kwargs())
    try:
        birth = process_start_time(child.pid)
        assert birth is not None
        owner = {"pid": child.pid, "birth": birth}
        deadline = time.monotonic() + 10.0
        while handoff._alive(owner):
            assert time.monotonic() < deadline, "the child never exited"
            time.sleep(0.05)
        if sys.platform != "darwin":
            assert process_start_time(child.pid) == birth  # Still readable: nothing reaped it yet.
        _write_record(owner, legacy, handoff.LEGACY)
        runtime = _runtime(profile[handoff.NEW])

        assert handoff.check(runtime, resident=True, now=0.0) == "restored-other"
        assert _untouched(legacy) and _record() is None
    finally:
        child.wait(timeout=10)


def test_a_failed_restore_stays_recorded_until_a_resident_restores_it(
    profile: Roots, serving: _Serving, force: SimpleNamespace,
) -> None:
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    _incoming(serving, profile[handoff.NEW])
    legacy.hooks[mdc.drain_kind()] = lambda: _select("legacy")
    legacy.faults[mdc.undrain_kind()] = "fail"

    assert handoff.retire_outgoing(profile[handoff.NEW])["outcome"] == "restore-failed"
    assert legacy.draining and _record() is not None
    record = _record()
    assert record is not None
    _write_record(_dead_owner(), legacy, record["target"]["footprint"])  # The activation owner exits.
    runtime = _runtime(profile[handoff.NEW])

    assert handoff.check(runtime, resident=True, now=0.0) == "restored-other"
    assert _untouched(legacy) and force.calls == [] and _record() is None


def test_a_daemon_drained_by_a_vanished_owner_restores_itself(
    profile: Roots, serving: _Serving,
) -> None:
    _select("new")
    serving(profile[handoff.LEGACY], LEGACY_PID)  # Creates the coordination directory.
    runtime = _runtime(profile[handoff.LEGACY])
    runtime.begin_drain()  # As the other footprint's drain request would.
    target = {"footprint": handoff.LEGACY, "pid": os.getpid(), "birth": None, "host": "127.0.0.1", "port": 1}
    (handoff.coordination_dir() / handoff.RECORD_NAME).write_text(
        json.dumps({"owner": _dead_owner(), "target": target}), encoding="utf-8",
    )

    assert handoff.check(runtime, resident=True, now=0.0) == "restored-self"
    assert not runtime.draining and runtime.accepting_requests()
    assert _record() is None


def test_an_unselected_new_daemon_retires_itself_after_confirmation(
    profile: Roots, serving: _Serving, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Rollback: an older legacy daemon need not know about the new footprint.
    _select("legacy")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    runtime = _runtime(profile[handoff.NEW])
    monkeypatch.setattr(handoff, "CHECK_INTERVAL_S", 0.0)

    runtime.sync_self_retire(resident=True)
    _settle(runtime)
    assert not runtime.retire_requested
    runtime.sync_self_retire(resident=True)
    _settle(runtime)
    assert runtime.retire_requested and runtime.draining
    assert _untouched(legacy)


def test_an_unselected_legacy_daemon_retires_itself_for_the_new_footprint(
    profile: Roots, serving: _Serving,
) -> None:
    _select("new")
    serving(profile[handoff.NEW], NEW_PID)
    runtime = _runtime(profile[handoff.LEGACY])

    assert handoff.check(runtime, resident=True, now=0.0) == "confirming"
    assert handoff.check(runtime, resident=True, now=10.0) == "retiring-self"
    assert runtime.retire_requested


def test_an_unselected_daemon_keeps_serving_without_a_serving_selected_daemon(
    profile: Roots, serving: _Serving,
) -> None:
    _select("legacy")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    legacy.draining = True
    runtime = _runtime(profile[handoff.NEW])

    assert handoff.check(runtime, resident=True, now=0.0) == "no-other"
    legacy.force_terminate()
    assert handoff.check(runtime, resident=True, now=10.0) == "no-other"
    assert not runtime.retire_requested


@pytest.mark.parametrize("case", ["custom-root", "invalid-selector", "not-resident", "passive"])
def test_resident_handoff_is_inert_outside_its_scope(
    case: str, profile: Roots, serving: _Serving, tmp_path: Path,
) -> None:
    _select("legacy")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    root = tmp_path / "custom" if case == "custom-root" else profile[handoff.NEW]
    root.mkdir(exist_ok=True)
    runtime = _runtime(root)
    if case == "invalid-selector":
        _select("both")
    if case == "passive":
        runtime.passive = True

    action = handoff.check(runtime, resident=case != "not-resident", now=0.0)

    assert action == ("inactive" if case in {"not-resident", "passive"} else "not-applicable")
    time.sleep(0.1)
    assert _untouched(legacy) and not runtime.retire_requested


def test_a_daemon_classifies_its_root_once_and_only_off_the_work_loop(
    profile: Roots, serving: _Serving, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _select("legacy")
    classified: list[Path] = []
    classify = handoff.classify

    def counted(root: Path) -> tuple[str, Path] | None:
        classified.append(root)
        return classify(root)

    monkeypatch.setattr(handoff, "classify", counted)
    custom = tmp_path / "custom"
    custom.mkdir()
    runtimes = {"custom": _runtime(custom), "new": _runtime(profile[handoff.NEW])}
    for runtime in runtimes.values():
        assert handoff.sync(runtime, resident=True) == "started"
        _settle(runtime)
    assert len(classified) == 2

    assert handoff.sync(runtimes["custom"], resident=True) == "not-applicable"
    assert handoff.sync(runtimes["new"], resident=True) == "throttled"
    assert handoff.check(runtimes["new"], resident=True, now=time.monotonic() + 3600.0) == "no-other"
    assert len(classified) == 2


@pytest.mark.parametrize("during", ["first-health", "final-health"])
def test_a_selector_reversal_during_confirmation_cancels_self_retirement(
    during: str, profile: Roots, serving: _Serving,
) -> None:
    _select("new")
    new = serving(profile[handoff.NEW], NEW_PID)
    runtime = _runtime(profile[handoff.LEGACY])
    health = mdc.health_kind()

    assert handoff.check(runtime, resident=True, now=0.0) == "confirming"
    if during == "first-health":
        new.hooks[health] = lambda: _select("legacy")
    else:
        # The selector is read only after the final health response, so this reversal still cancels.
        new.hooks[health] = lambda: new.hooks.__setitem__(health, lambda: _select("legacy"))
    assert handoff.check(runtime, resident=True, now=10.0) == "selection-changed"
    assert not runtime.retire_requested and not runtime.draining


def test_a_selector_reversal_while_retiring_cancels_the_owned_retirement(
    profile: Roots, serving: _Serving,
) -> None:
    _select("new")
    serving(profile[handoff.NEW], NEW_PID)
    root = profile[handoff.LEGACY]
    mdc.publish_route(mdc.pick_free_port(), root=root, pid=os.getpid(), version="1.0.0")
    runtime = _runtime(root)
    assert handoff.check(runtime, resident=True, now=0.0) == "confirming"
    assert handoff.check(runtime, resident=True, now=10.0) == "retiring-self"
    assert runtime.retire_requested

    _select("legacy")
    assert handoff.check(runtime, resident=True, now=20.0) == "self-retire-cancelled"
    assert not runtime.retire_requested and runtime.accepting_requests()


def test_a_slow_peer_never_stalls_the_resident_work_loop(
    profile: Roots, serving: _Serving, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A replacement that accepts connections but stops answering must not stall the survivor's loop.
    _select("legacy")
    serving(profile[handoff.LEGACY], LEGACY_PID)
    runtime = _runtime(profile[handoff.NEW])
    entered, release = threading.Event(), threading.Event()

    def stalled(target: dict[str, Any], root: Path, *, timeout: float = 3.0) -> dict[str, Any] | None:
        entered.set()
        release.wait(10.0)
        return None

    monkeypatch.setattr(handoff, "_health", stalled)
    try:
        started = time.monotonic()
        runtime.sync_self_retire(resident=True)
        assert time.monotonic() - started < 0.5
        assert entered.wait(5.0)
        started = time.monotonic()
        assert handoff.sync(runtime, resident=True) == "checking"
        assert time.monotonic() - started < 0.5
    finally:
        release.set()
    _settle(runtime)
    assert handoff.sync(runtime, resident=True) == "throttled"
    assert not runtime.retire_requested and runtime.accepting_requests()


def test_checks_back_off_while_a_live_peer_does_not_answer(
    profile: Roots, serving: _Serving, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _select("legacy")
    serving(profile[handoff.LEGACY], LEGACY_PID)
    runtime = _runtime(profile[handoff.NEW])
    answering = threading.Event()
    health = handoff._health

    def maybe(target: dict[str, Any], root: Path, *, timeout: float = 3.0) -> dict[str, Any] | None:
        return health(target, root, timeout=timeout) if answering.is_set() else None

    monkeypatch.setattr(handoff, "_health", maybe)

    assert handoff.check(runtime, resident=True, now=0.0) == "no-other"
    assert handoff.check(runtime, resident=True, now=5.0) == "throttled"
    assert handoff.check(runtime, resident=True, now=10.0) == "no-other"
    assert handoff.check(runtime, resident=True, now=29.0) == "throttled"
    assert handoff.check(runtime, resident=True, now=30.0) == "no-other"
    answering.set()
    assert handoff.check(runtime, resident=True, now=69.0) == "throttled"
    assert handoff.check(runtime, resident=True, now=70.0) == "confirming"
    # An answer resets the backoff to the normal interval.
    assert handoff.check(runtime, resident=True, now=75.0) == "retiring-self"


class _Watch:
    """A fake kqueue exit watch; signaling the watched process makes it exit."""

    def __init__(self) -> None:
        self.exited = False
        self.waits: list[float] = []
        self.closed = False

    def wait(self, timeout: float) -> bool:
        self.waits.append(timeout)
        return self.exited

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def darwin(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Force-stop as on macOS, with native identity, the exit watch and the signal faked."""
    watch = _Watch()
    state = SimpleNamespace(
        watch=watch, birth="100:1", reborn=None, open_error=None, opened=[], signals=[], on_kill=None,
    )
    real_kill = os.kill

    def open_process(pid: int, birth: str) -> _Watch:
        state.opened.append((pid, birth))
        if state.open_error is not None:
            raise state.open_error
        if birth != state.birth:
            raise ProcessLookupError("process identity does not match captured reference")
        return watch

    def kill(pid: int, sig: int) -> None:
        if pid not in (LEGACY_PID, NEW_PID):
            real_kill(pid, sig)
            return
        state.signals.append((pid, sig))
        watch.exited = True
        if state.on_kill is not None:
            state.on_kill()

    monkeypatch.setattr(handoff, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(handoff, "open_process", open_process)
    monkeypatch.setattr(handoff, "native_identity", lambda pid: (state.reborn or state.birth, False))
    monkeypatch.setattr(os, "kill", kill)
    return state


def test_the_darwin_cutoff_signals_only_the_watched_process(darwin: SimpleNamespace) -> None:
    result = handoff._terminate(LEGACY_PID, "100:1", exit_timeout=99.0)

    assert result == {"killed": True, "identity_verified": True, "exit_confirmed": True, "method": "darwin-kqueue"}
    assert darwin.opened == [(LEGACY_PID, "100:1")]
    assert darwin.signals == [(LEGACY_PID, signal.SIGTERM)]
    assert darwin.watch.waits == [0, 30.0] and darwin.watch.closed


@pytest.mark.parametrize("case", ["reused", "exited", "unwatchable", "unknown-birth"])
def test_the_darwin_cutoff_never_signals_an_unproven_process(case: str, darwin: SimpleNamespace) -> None:
    birth: str | None = "100:1"
    if case == "reused":
        darwin.reborn = "200:2"  # The pid was reused after the watch was registered.
    elif case == "exited":
        darwin.watch.exited = True
    elif case == "unwatchable":
        darwin.open_error = ProcessLookupError("process identity does not match captured reference")
    else:
        birth = None

    result = handoff._terminate(LEGACY_PID, birth, exit_timeout=5.0)

    assert darwin.signals == [] and result["killed"] is False
    assert result.get("exit_confirmed", False) is (case == "exited")
    assert darwin.watch.closed is (case in {"reused", "exited"})
    assert darwin.opened == ([] if case == "unknown-birth" else [(LEGACY_PID, "100:1")])


def test_a_darwin_outgoing_daemon_that_does_not_exit_is_stopped_through_its_exit_watch(
    profile: Roots, serving: _Serving, force: SimpleNamespace, darwin: SimpleNamespace,
) -> None:
    # Without a pidfd, zdd's identity-bound kill cannot stop an older daemon that lacks self-retirement.
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    _incoming(serving, profile[handoff.NEW])
    legacy.busy.set()
    darwin.birth = f"birth-{LEGACY_PID}"
    darwin.on_kill = legacy.force_terminate

    result = handoff.retire_outgoing(profile[handoff.NEW], deadline_s=3.0)

    assert result["outcome"] == "force-stopped"
    assert darwin.signals == [(LEGACY_PID, signal.SIGTERM)] and force.calls == []
    assert not legacy.alive and _record() is None
