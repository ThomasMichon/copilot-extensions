"""The resident mux daemon converges on one daemon across install footprints (#15681)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from test_mux_daemon_cutover_helper import _FakeMuxDaemon, _wait_for

from worktree_manager import mux_daemon
from worktree_manager import mux_daemon_cutover as mdc
from worktree_manager import mux_footprint_handoff as handoff
from worktree_manager.mux_file_lock import _try_lock_file_once, _unlock_file


class _Peer(_FakeMuxDaemon):
    """A fake daemon reporting its pid (and ``active`` when set) with injectable faults."""

    def __init__(self, pid: int, **kwargs):
        super().__init__(pid, **kwargs)
        self.active: bool | None = None  # None: an older daemon that omits ``active``.
        self.faults: dict[str, str] = {}  # kind -> "fail" (before effect) | "lose" (after effect)
        self.hooks: dict[str, object] = {}  # kind -> callable run before handling

    def _compute(self, kind: str, payload: dict) -> dict:
        hook = self.hooks.pop(kind, None)
        if hook is not None:
            hook()
        fault = self.faults.pop(kind, None)
        if fault == "fail":
            raise RuntimeError(f"injected {kind} failure")
        result = super()._compute(kind, payload)
        if kind == mdc.health_kind():
            result["pid"] = self.pid
            if self.active is not None:
                result["active"] = self.active
        if fault == "lose":
            raise RuntimeError(f"injected lost {kind} response")
        return result


def _record() -> dict | None:
    path = handoff.coordination_dir() / handoff.RECORD_NAME
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _dead_owner() -> dict:
    return {"pid": os.getpid(), "birth": "not-this-process"}


@pytest.fixture
def profile(tmp_path, monkeypatch):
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


@pytest.fixture
def serving():
    """Start a fake daemon routed as the active endpoint of a footprint root."""
    started = []

    def start(root: Path, pid: int) -> _Peer:
        daemon = _Peer(pid, token=mdc.load_or_create_control_token(root))
        daemon.start(mdc.pick_free_port())
        mdc.publish_route(daemon.port, root=root, pid=pid, version=daemon.generation)
        started.append(daemon)
        return daemon

    yield start
    for daemon in started:
        daemon.force_terminate()


def _runtime(root: Path) -> mux_daemon.MuxDaemonRuntime:
    return mux_daemon.MuxDaemonRuntime(root / "registry.json", root=root)


def test_selected_new_daemon_retires_the_legacy_daemon(profile, serving):
    _select("new")
    legacy = serving(profile[handoff.LEGACY], 101)
    runtime = _runtime(profile[handoff.NEW])

    assert handoff.sync(runtime, resident=True, now=0.0) == "retired-other"
    _wait_for(lambda: not legacy.alive, timeout=5.0, message="legacy daemon never shut down")
    assert legacy.shutdown_requested
    assert not runtime.retire_requested and runtime.accepting_requests()


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length paths")
def test_extended_length_root_is_classified_as_its_footprint(profile, serving):
    # Installed new-footprint daemons run from a \\?\-prefixed root (#15681 conformance).
    _select("new")
    legacy = serving(profile[handoff.LEGACY], 101)
    runtime = _runtime(Path("\\\\?\\" + str(profile[handoff.NEW])))

    assert handoff.classify(Path(runtime.root)) == (handoff.NEW, profile[handoff.LEGACY])
    assert handoff.sync(runtime, resident=True, now=0.0) == "retired-other"
    _wait_for(lambda: not legacy.alive, timeout=5.0, message="legacy daemon never shut down")


def test_busy_legacy_daemon_is_restored_and_retried(profile, serving):
    _select("new")
    legacy = serving(profile[handoff.LEGACY], 101)
    legacy.busy.set()
    runtime = _runtime(profile[handoff.NEW])

    assert handoff.sync(runtime, resident=True, now=0.0) == "drain-deferred"
    assert legacy.alive and not legacy.draining and not legacy.shutdown_requested
    assert handoff.sync(runtime, resident=True, now=1.0) == "throttled"
    legacy.busy.clear()
    assert handoff.sync(runtime, resident=True, now=handoff.CHECK_INTERVAL_S) == "retired-other"


def test_unselected_new_daemon_retires_itself_after_confirmation(profile, serving, monkeypatch):
    # Rollback: an older legacy daemon need not know about the new footprint.
    _select("legacy")
    legacy = serving(profile[handoff.LEGACY], 101)
    runtime = _runtime(profile[handoff.NEW])
    monkeypatch.setattr(handoff, "CHECK_INTERVAL_S", 0.0)

    runtime.sync_self_retire(resident=True)
    assert not runtime.retire_requested
    runtime.sync_self_retire(resident=True)
    assert runtime.retire_requested and runtime.draining
    assert legacy.alive and not legacy.draining


def test_unselected_daemon_keeps_serving_without_a_healthy_selected_daemon(profile, serving):
    _select("legacy")
    legacy = serving(profile[handoff.LEGACY], 101)
    legacy.draining = True
    runtime = _runtime(profile[handoff.NEW])

    assert handoff.sync(runtime, resident=True, now=0.0) == "no-other"
    legacy.force_terminate()
    assert handoff.sync(runtime, resident=True, now=10.0) == "no-other"
    assert not runtime.retire_requested


def test_unselected_legacy_daemon_retires_itself_for_the_new_footprint(profile, serving):
    _select("new")
    serving(profile[handoff.NEW], 202)
    runtime = _runtime(profile[handoff.LEGACY])

    assert handoff.sync(runtime, resident=True, now=0.0) == "confirming"
    assert handoff.sync(runtime, resident=True, now=10.0) == "retiring-self"
    assert runtime.retire_requested


@pytest.mark.parametrize("case", ["custom-root", "invalid-selector", "not-resident", "passive"])
def test_handoff_is_inert_outside_its_scope(case, profile, serving, tmp_path):
    _select("new")
    legacy = serving(profile[handoff.LEGACY], 101)
    root = tmp_path / "custom" if case == "custom-root" else profile[handoff.NEW]
    root.mkdir(exist_ok=True)
    runtime = _runtime(root)
    if case == "invalid-selector":
        _select("both")
    if case == "passive":
        runtime.passive = True

    action = handoff.sync(runtime, resident=case != "not-resident", now=0.0)

    assert action == ("inactive" if case in {"not-resident", "passive"} else "not-applicable")
    time.sleep(0.1)
    assert legacy.alive and not legacy.draining


# Use pids that no real process holds, so a peer's liveness is decided only by reaching it.
LEGACY_PID = 999_901
NEW_PID = 999_902


@pytest.mark.parametrize("selected", ["new", "legacy"])
def test_a_routed_passive_peer_is_not_treated_as_serving(selected, profile, serving):
    # A passive successor reports ready but rejects normal work: it neither retires nor is retired.
    _select(selected)
    peer_footprint = handoff.LEGACY if selected == "new" else handoff.NEW
    peer = serving(profile[peer_footprint], LEGACY_PID)
    peer.active = False
    runtime = _runtime(profile[handoff.NEW])

    assert handoff.sync(runtime, resident=True, now=0.0) == "no-other"
    assert handoff.sync(runtime, resident=True, now=10.0) == "no-other"
    assert peer.alive and not peer.draining and not peer.shutdown_requested
    assert not runtime.retire_requested and runtime.accepting_requests()
    assert _record() is None


def test_a_lost_drain_response_keeps_the_retirement_owned_and_retries(profile, serving):
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    legacy.faults[mdc.drain_kind()] = "lose"
    runtime = _runtime(profile[handoff.NEW])

    assert handoff.sync(runtime, resident=True, now=0.0) == "retire-pending"
    assert legacy.draining and not legacy.shutdown_requested
    assert _record()["target"]["pid"] == LEGACY_PID
    # The drained peer reports draining; the recorded attempt is still reconciled.
    assert handoff.sync(runtime, resident=True, now=10.0) == "retired-other"
    _wait_for(lambda: not legacy.alive, timeout=5.0, message="legacy daemon never shut down")
    assert _record() is None


def test_a_failed_shutdown_is_retried_from_the_record(profile, serving):
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    legacy.faults[mdc.shutdown_kind()] = "fail"
    runtime = _runtime(profile[handoff.NEW])

    assert handoff.sync(runtime, resident=True, now=0.0) == "retire-pending"
    assert legacy.draining and not legacy.shutdown_requested
    assert handoff.sync(runtime, resident=True, now=10.0) == "retired-other"
    _wait_for(lambda: not legacy.alive, timeout=5.0, message="legacy daemon never shut down")


def test_a_failed_undrain_is_restored_once_selection_reverses(profile, serving):
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    legacy.busy.set()
    legacy.faults[mdc.undrain_kind()] = "fail"
    runtime = _runtime(profile[handoff.NEW])

    assert handoff.sync(runtime, resident=True, now=0.0) == "restore-failed"
    assert legacy.draining and _record() is not None
    _select("legacy")
    assert handoff.sync(runtime, resident=True, now=10.0) == "restored-other"
    assert legacy.alive and not legacy.draining and not legacy.shutdown_requested
    assert _record() is None


def test_a_restarted_selected_daemon_adopts_an_orphaned_retirement(profile, serving):
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    legacy.draining = True
    target = {"footprint": handoff.LEGACY, "pid": LEGACY_PID, "birth": None, "host": "127.0.0.1", "port": legacy.port}
    (handoff.coordination_dir() / handoff.RECORD_NAME).write_text(
        json.dumps({"owner": _dead_owner(), "target": target}), encoding="utf-8",
    )
    runtime = _runtime(profile[handoff.NEW])

    assert handoff.sync(runtime, resident=True, now=0.0) == "retired-other"
    _wait_for(lambda: not legacy.alive, timeout=5.0, message="legacy daemon never shut down")
    assert _record() is None


def test_a_daemon_drained_by_a_vanished_owner_restores_itself(profile, serving):
    _select("new")
    serving(profile[handoff.LEGACY], LEGACY_PID)  # Creates the coordination directory.
    runtime = _runtime(profile[handoff.LEGACY])
    runtime.begin_drain()  # As the other footprint's drain request would.
    target = {"footprint": handoff.LEGACY, "pid": os.getpid(), "birth": None, "host": "127.0.0.1", "port": 1}
    (handoff.coordination_dir() / handoff.RECORD_NAME).write_text(
        json.dumps({"owner": _dead_owner(), "target": target}), encoding="utf-8",
    )

    assert handoff.sync(runtime, resident=True, now=0.0) == "restored-self"
    assert not runtime.draining and runtime.accepting_requests()
    assert _record() is None


def test_a_selector_reversal_during_drain_restores_only_the_owned_drain(profile, serving):
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    legacy.hooks[mdc.drain_kind()] = lambda: _select("legacy")
    runtime = _runtime(profile[handoff.NEW])

    assert handoff.sync(runtime, resident=True, now=0.0) == "restored-other"
    time.sleep(0.3)
    assert legacy.alive and not legacy.draining and not legacy.shutdown_requested
    assert not runtime.retire_requested and _record() is None


def test_a_selector_reversal_during_confirmation_cancels_self_retirement(profile, serving):
    _select("new")
    new = serving(profile[handoff.NEW], NEW_PID)
    runtime = _runtime(profile[handoff.LEGACY])

    assert handoff.sync(runtime, resident=True, now=0.0) == "confirming"
    new.hooks[mdc.health_kind()] = lambda: _select("legacy")
    assert handoff.sync(runtime, resident=True, now=10.0) == "selection-changed"
    assert not runtime.retire_requested and not runtime.draining


def test_a_selector_reversal_while_retiring_cancels_the_owned_retirement(profile, serving):
    _select("new")
    serving(profile[handoff.NEW], NEW_PID)
    root = profile[handoff.LEGACY]
    mdc.publish_route(mdc.pick_free_port(), root=root, pid=os.getpid(), version="1.0.0")
    runtime = _runtime(root)
    assert handoff.sync(runtime, resident=True, now=0.0) == "confirming"
    assert handoff.sync(runtime, resident=True, now=10.0) == "retiring-self"
    assert runtime.retire_requested

    _select("legacy")
    assert handoff.sync(runtime, resident=True, now=20.0) == "self-retire-cancelled"
    assert not runtime.retire_requested and runtime.accepting_requests()


def test_checks_from_both_footprints_are_serialized(profile, serving):
    _select("new")
    legacy = serving(profile[handoff.LEGACY], LEGACY_PID)
    runtime = _runtime(profile[handoff.NEW])
    with open(handoff.coordination_dir() / handoff.LOCK_NAME, "a+b") as held:
        assert _try_lock_file_once(held)  # The other footprint's check is in progress.
        try:
            assert handoff.sync(runtime, resident=True, now=0.0) == "busy"
        finally:
            _unlock_file(held)
    assert legacy.alive and not legacy.draining
    assert handoff.sync(runtime, resident=True, now=10.0) == "retired-other"
