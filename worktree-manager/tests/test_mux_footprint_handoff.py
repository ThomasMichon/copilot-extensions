"""The resident mux daemon converges on one daemon across install footprints (#15681)."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from test_mux_daemon_cutover_helper import _FakeMuxDaemon, _wait_for

from worktree_manager import mux_daemon
from worktree_manager import mux_daemon_cutover as mdc
from worktree_manager import mux_footprint_handoff as handoff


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

    def start(root: Path, pid: int) -> _FakeMuxDaemon:
        daemon = _FakeMuxDaemon(pid, token=mdc.load_or_create_control_token(root))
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
