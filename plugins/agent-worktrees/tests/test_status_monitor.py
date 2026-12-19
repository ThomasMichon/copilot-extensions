"""Tests for the resident, coalescing ``status-monitor``.

The monitor consolidates the per-session ``status-updater`` loops into a single
process (the work-coalescing-singleton service tier): one coalesced sweep
refreshes every live ``wt-*`` session's bar, the per-session registry doubles as
a refcount, and the monitor idle-exits when the last session goes. It is opt-in
via ``AGENT_WORKTREES_STATUS_MONITOR``; unset, the per-session updater is
unchanged. These tests drive the pure sweep + registry + routing seams without a
real mux.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, cast

import argparse
import json
import os
import threading
import time
import types
import sys
from importlib import import_module
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import agent_procutil
import pytest
import single_instance_lease

from agent_worktrees import config as cfg, status_monitor_recovery_contract as guarded_recovery
from agent_worktrees.config_cache import ConfigCacheSession
from work_coalescing_singleton import CoalescingServer
from zdd import breadcrumb
from agent_worktrees import output
from agent_worktrees import session_catalog
from agent_worktrees import status_monitor_reap_stale
from agent_worktrees import status_monitor_runtime
from agent_worktrees import worktree_identity

# Conftest loads this lazy-dispatched, monkeypatchable command surface at runtime.
m = import_module("agent_worktrees.__main__")


def test_status_monitor_registered() -> None:
    assert m.COMMAND_MAP["status-monitor"] is m.cmd_status_monitor
    assert m._WORKTREE_VERBS["status-monitor"] == "status-monitor"
    # main() must not try to resolve a project for it (it resolves per-session),
    # and the launcher reap must never kill the resident tracker.
    assert "status-monitor" in m._NO_PROJECT_COMMANDS
    assert "status-monitor" in m._LAUNCHER_REAP_VETOES


def test_status_monitor_exits_immediately_when_lease_already_held(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The atomic exclusivity gate must run BEFORE the existing lock-file
    liveness check, and losing the race must return before any lock-file
    write or further setup -- a losing caller exits in microseconds instead
    of running on as an undetected duplicate until some later periodic
    re-check happens to notice a sibling."""

    class _AlwaysHeld:
        def __init__(self: Any, *_a: Any, **_kw: Any) -> None:
            pass

        def acquire(self: Any) -> None:
            raise single_instance_lease.AlreadyRunningError(tmp_path / "status-monitor.lock", 999)

    monkeypatch.setattr(single_instance_lease, "SingleInstance", _AlwaysHeld)
    write_calls: list[Any] = []
    monkeypatch.setattr(m.locks, "write_lock", lambda *a, **kw: write_calls.append((a, kw)))

    args = argparse.Namespace(interval=15, passive=False, control_port=None)
    assert m.cmd_status_monitor(args) == 0
    assert write_calls == [], "must return before the lock-file write, not just before the main loop"


def test_status_monitor_proceeds_when_lease_is_won(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The inverse: winning the atomic gate must not itself block the
    existing lock-file publish (so other tooling -- the status bar, a
    sibling's supersession check -- still sees this monitor's metadata)."""
    acquired: list[Any] = []

    class _AlwaysWins:
        def __init__(self: Any, *_a: Any, **_kw: Any) -> None:
            pass

        def acquire(self: Any) -> None:
            acquired.append(True)

        def release(self: Any) -> None:
            pass

    monkeypatch.setattr(single_instance_lease, "SingleInstance", _AlwaysWins)
    write_calls: list[Any] = []
    monkeypatch.setattr(m.locks, "write_lock", lambda *a, **kw: cast(Callable[..., Any], write_calls.append)((a, kw)) or True)
    # No OTHER monitor owns the lock-file side either, so `_other_current_
    # monitor` is False and we reach the write.
    monkeypatch.setattr(m.locks, "read_lock", lambda *a, **kw: None)
    monkeypatch.setattr(m.locks, "lock_is_live", lambda *a, **kw: False)

    def _raise_to_exit_before_the_loop(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("reached the resident loop -- test stops here by design")

    # `session_catalog.ResidentSessionReconciler` is the first real
    # object construction reached AFTER the gate + lock-file write this
    # test cares about, well before the actual indefinite sweep loop
    # (`threading.Event()`, used for `shutdown_requested`, fires much
    # EARLIER in this function -- before the gate even runs -- so it can't
    # serve as a "stop here" marker for this test).
    monkeypatch.setattr(session_catalog, "ResidentSessionReconciler", _raise_to_exit_before_the_loop)

    args = argparse.Namespace(interval=15, passive=False, control_port=None)
    with pytest.raises(RuntimeError, match="reached the resident loop"):
        m.cmd_status_monitor(args)
    assert acquired == [True], "must acquire the ownership lease exactly once"
    assert len(write_calls) == 1
    assert write_calls[0][0][0] == m._monitor_lock_path(), "wrote the real monitor lock path"


def test_status_monitor_passive_mode_skips_the_lease_entirely(monkeypatch: pytest.MonkeyPatch) -> None:
    """Passive mode never competes for ownership (matches the pre-existing
    `_other_current_monitor` early return for `passive_mode`) -- it must not
    even attempt to acquire the lease."""
    from agent_worktrees import status_monitor_cutover

    constructed: list[Any] = []

    class _Tracking:
        def __init__(self: Any, *a: Any, **kw: Any) -> None:
            constructed.append((a, kw))

        def acquire(self: Any) -> None:
            raise AssertionError("passive mode must never acquire the lease")

    monkeypatch.setattr(single_instance_lease, "SingleInstance", _Tracking)
    monkeypatch.setattr(status_monitor_cutover, "SingleInstance", _Tracking)

    def _raise_to_exit_before_the_loop(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("reached the resident loop -- test stops here by design")

    monkeypatch.setattr(session_catalog, "ResidentSessionReconciler", _raise_to_exit_before_the_loop)
    monkeypatch.setattr(m.locks, "read_lock", lambda *a, **kw: None)
    monkeypatch.setattr(m.locks, "lock_is_live", lambda *a, **kw: False)

    args = argparse.Namespace(interval=15, passive=True, control_port=None)
    with pytest.raises(RuntimeError, match="reached the resident loop"):
        m.cmd_status_monitor(args)
    assert constructed == [], "passive mode must not construct a SingleInstance at all"


def test_status_monitor_lease_does_not_collide_with_metadata_file(tmp_path: Path) -> None:
    """Real-interaction regression for a High-severity review finding
    (PR #5412): the ownership lease and the pre-existing metadata lock file
    must be genuinely separate files. `SingleInstance.acquire()` writes its
    own pid bytes into the first bytes of whatever file it locks, and
    `_locks.write_lock()` separately replaces its target file's entire
    contents via `os.replace` (a new inode at the same path) -- sharing one
    path would have either write corrupt the other, and on POSIX a metadata
    replace would strand the held flock on the old inode, silently
    defeating the gate for the next contender that opens the replacement.
    No mocking of `single_instance_lease` here -- this exercises the real
    primitive against a real temp directory, exactly as the review
    requested."""
    lease = single_instance_lease.SingleInstance(
        tmp_path, service="status-monitor", lock_name="status-monitor-singleton.lock"
    )
    lease.acquire()
    try:
        metadata_path = tmp_path / "status-monitor.lock"
        assert metadata_path != lease.lock_path, "lease and metadata must be distinct files"

        # Metadata writes (and the repeated os.replace churn a live monitor
        # does on every sweep) must never disturb the held lease.
        assert m.locks.write_lock(metadata_path, extra={"prefix": "/fake", "mux": True})
        data = m.locks.read_lock(metadata_path)
        assert data is not None and data["prefix"] == "/fake", "metadata must survive acquisition"

        # A second attempt on the SAME lease name, while the first is held,
        # must be rejected -- the actual exclusivity guarantee under test.
        contender = single_instance_lease.SingleInstance(
            tmp_path, service="status-monitor", lock_name="status-monitor-singleton.lock"
        )
        with pytest.raises(single_instance_lease.AlreadyRunningError):
            contender.acquire()

        # ... and a further metadata write/read after the contention attempt
        # must still work -- proving the earlier replace never touched the
        # lease's inode.
        assert m.locks.write_lock(metadata_path, extra={"prefix": "/fake2", "mux": False})
        data2 = m.locks.read_lock(metadata_path)
        assert data2 is not None and data2["prefix"] == "/fake2"
    finally:
        lease.release()


def test_status_monitor_aborts_startup_when_publication_write_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression for a High-severity review finding (PR #5412):
    `locks.write_lock()` is best-effort and returns ``False`` (never
    raises) on an I/O failure. Continuing anyway after a failed publish
    would leave us believing we're the published owner when no metadata
    actually says so. Startup must abort (nonzero exit) rather than
    proceed on a failed write, and must still release the lease it
    acquired."""
    released: list[str] = []

    class _TrackRelease:
        def __init__(self: Any, *_a: Any, lock_name: Any=None, **_kw: Any) -> None:
            self._lock_name = lock_name

        def acquire(self: Any) -> None:
            pass

        def release(self: Any) -> None:
            released.append(self._lock_name)

    monkeypatch.setattr(single_instance_lease, "SingleInstance", _TrackRelease)
    monkeypatch.setattr(m.locks, "read_lock", lambda *_a, **_kw: None)
    monkeypatch.setattr(m.locks, "lock_is_live", lambda *_a, **_kw: False)
    monkeypatch.setattr(m.locks, "write_lock", lambda *_a, **_kw: False)

    args = argparse.Namespace(interval=15, passive=False, control_port=None)
    assert m.cmd_status_monitor(args) != 0, "a failed publish must abort startup, not continue"
    assert released == ["status-monitor-singleton.lock"], (
        "the ownership lease must still be released on this failure path"
    )


def test_resident_lifecycle_requests_wait_for_their_deadline() -> None:
    assert m._resident_hook_lock_timeout("sessionStart", 4.75) == 3.75
    assert m._resident_hook_lock_timeout("sessionStart", 0.75) == 0.0
    assert m._resident_hook_lock_timeout("preToolUse", 1.75) == 0.05
    assert m._resident_hook_lock_timeout("postToolUse", 0.02) == 0.02


def test_ordinary_hooks_yield_to_waiting_lifecycle_request() -> None:
    priority = types.SimpleNamespace(is_set=lambda: True)

    assert m._resident_hook_should_yield("preToolUse", priority) is True
    assert m._resident_hook_should_yield("postToolUse", priority) is True
    assert m._resident_hook_should_yield("sessionStart", priority) is False


def test_identical_resident_lifecycle_requests_coalesce() -> None:
    payload: dict[Any, Any] = {
        "sessionId": "session-1",
        "cwd": str(m.Path.cwd()),
        "source": "resume",
        "timestamp": 1_800_000_000.25,
        "_agentWorktrees": {"pluginVersion": "1.5.3-dev759"},
    }
    claims: dict[Any, Any] = {}

    launch_key, claimed = m._claim_resident_lifecycle(payload, claims, now=10.0)
    duplicate_key, duplicate_claimed = m._claim_resident_lifecycle(payload, claims, now=10.0)

    assert launch_key
    assert duplicate_key == launch_key
    assert claimed is True
    assert duplicate_claimed is False


def test_distinct_resident_lifecycle_requests_do_not_coalesce() -> None:
    first: dict[Any, Any] = {
        "sessionId": "session-1",
        "cwd": str(m.Path.cwd()),
        "source": "resume",
        "timestamp": 1_800_000_000.25,
        "_agentWorktrees": {"pluginVersion": "1.5.3-dev759"},
    }
    second: dict[Any, Any] = {**first, "timestamp": 1_800_000_000.5}
    claims: dict[Any, Any] = {}

    first_key, first_claimed = m._claim_resident_lifecycle(first, claims, now=10.0)
    second_key, second_claimed = m._claim_resident_lifecycle(second, claims, now=10.0)

    assert first_key != second_key
    assert first_claimed is True
    assert second_claimed is True


def test_completed_resident_lifecycle_claim_expires() -> None:
    payload: dict[Any, Any] = {
        "sessionId": "session-1",
        "cwd": str(m.Path.cwd()),
        "source": "resume",
        "timestamp": 1_800_000_000.25,
        "_agentWorktrees": {"pluginVersion": "1.5.3-dev759"},
    }
    launch_key = m._session_lifecycle_launch_key(payload, "1.5.3-dev759")
    claims: dict[Any, Any] = {launch_key: 20.0}

    duplicate_key, duplicate_claimed = m._claim_resident_lifecycle(payload, claims, now=19.0)
    retried_key, retried_claimed = m._claim_resident_lifecycle(payload, claims, now=20.0)

    assert duplicate_key == launch_key
    assert duplicate_claimed is False
    assert retried_key == launch_key
    assert retried_claimed is True


def test_completed_resident_lifecycle_claim_is_retained() -> None:
    claims: dict[Any, Any] = {"launch-key": float("inf")}

    m._release_resident_lifecycle("launch-key", claims, completed=True, now=10.0)

    assert claims == {"launch-key": 10.0 + m._RESIDENT_LIFECYCLE_DEDUPE_S}


def test_failed_resident_lifecycle_claim_is_released() -> None:
    claims: dict[Any, Any] = {"launch-key": float("inf")}

    m._release_resident_lifecycle("launch-key", claims, completed=False, now=10.0)

    assert claims == {}


def test_monitor_yields_to_waiting_lifecycle_request(monkeypatch: pytest.MonkeyPatch) -> None:
    states = iter((True, True, False))
    priority = types.SimpleNamespace(is_set=lambda: next(states))
    sleeps: list[Any] = []
    monkeypatch.setattr(m.time, "sleep", sleeps.append)

    m._wait_for_lifecycle_priority(priority)

    assert sleeps == [0.01, 0.01]


def test_reconcile_sessions_registered() -> None:
    assert m.COMMAND_MAP["reconcile-sessions"] is m.cmd_reconcile_sessions
    assert m._WORKTREE_VERBS["reconcile-sessions"] == "reconcile-sessions"
    assert "reconcile-sessions" in m._NO_PROJECT_COMMANDS


def test_reconcile_sessions_emits_one_bounded_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[Any, Any] = {}

    class _Reconciler:
        def __init__(self: Any, **kwargs: Any) -> None:
            captured["budgets"] = kwargs

        def observe_mux(self: Any, names: Any) -> Any:
            captured["mux"] = names

        @property
        def has_mux_observation(self: Any) -> Any:
            return "mux" in captured

        def step(self: Any) -> Any:
            return {"projection_written": 1}

    monkeypatch.setattr(
        "agent_worktrees.session_catalog.ResidentSessionReconciler",
        _Reconciler,
    )
    monkeypatch.setattr(m.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        output,
        "_json_output",
        lambda value: captured.update({"output": value}),
    )

    assert (
        m.cmd_reconcile_sessions(
            argparse.Namespace(
                record_budget=2,
                session_budget=3,
                projection_budget=4,
            )
        )
        == 0
    )
    assert captured["budgets"] == {
        "record_budget": 2,
        "session_budget": 3,
        "projection_budget": 4,
    }
    assert captured["mux"] == set()
    assert captured["output"] == {
        "projection_written": 1,
        "mux_observed": True,
    }


@pytest.mark.parametrize(
    "val,expected",
    [
        ("1", True),
        ("true", True),
        ("YES", True),
        ("on", True),
        ("", True),
        ("nope", True),
        ("0", False),
        ("false", False),
        ("no", False),
        ("off", False),
    ],
)
def test_enabled_env(monkeypatch: pytest.MonkeyPatch, val: Any, expected: Any) -> None:
    monkeypatch.setenv("AGENT_WORKTREES_STATUS_MONITOR", val)
    assert m._status_monitor_enabled() is expected


def test_enabled_env_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default-on: absent the env var, the monitor is enabled (opt-out)."""
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    assert m._status_monitor_enabled() is True


def test_env_override_has_no_effect_outside_the_test_harness(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real guarantee this flag exists to provide: a value that would
    disable the monitor under the test harness must have NO effect once
    ``PYTEST_CURRENT_TEST`` is absent -- i.e. in a real operator session.
    This is what makes the resident monitor mandatory, always-on
    infrastructure rather than an operator-facing opt-out."""
    monkeypatch.setenv("AGENT_WORKTREES_STATUS_MONITOR", "0")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert m._status_monitor_enabled() is True, (
        "disabling via the env var must be a no-op once this isn't running "
        "under the test harness"
    )


def test_env_override_still_works_under_the_test_harness(monkeypatch: pytest.MonkeyPatch) -> None:
    """The companion guarantee: the SAME env var must still work exactly as
    before for test isolation, as long as ``PYTEST_CURRENT_TEST`` is set --
    which pytest sets automatically for every test, so this is the normal
    in-suite behavior with zero changes needed to any existing test."""
    monkeypatch.setenv("AGENT_WORKTREES_STATUS_MONITOR", "0")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "some-test (call)")
    assert m._status_monitor_enabled() is False


def test_registry_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: tmp_path / "reg")
    assert m._register_session_for_monitor("wt-a", "/w/a") is True
    assert m._register_session_for_monitor("wt-b", "/w/b") is True
    assert m._register_session_for_monitor("", "/w/x") is False  # no session
    assert m._register_session_for_monitor("wt-c", None) is False  # no path
    reg = m._read_monitor_registry(tmp_path / "reg")
    assert reg == {"wt-a": "/w/a", "wt-b": "/w/b"}


@pytest.mark.parametrize(
    "bad", ["../evil", "wt-../../x", "/abs/path", "wt-a/b", "wt-a\\b", "notwt"]
)
def test_registry_rejects_unsafe_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: Any) -> None:
    """``--session`` is untrusted: a traversal / absolute / non-wt name must be
    rejected (never escape the registry dir), so it writes nothing."""
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    assert m._valid_monitor_session(bad) is False
    assert m._register_session_for_monitor(bad, "/w/a") is False
    if reg.exists():
        assert list(reg.iterdir()) == []


def _capture_set(monkeypatch: pytest.MonkeyPatch) -> Any:
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        m,
        "_monitor_mux_set",
        lambda mux_bin, sess, opt, val: cast(Callable[..., Any], calls.append)((sess, opt, val)) or True,
    )
    return calls


def test_sweep_serves_live_registered_and_prunes_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    m._register_session_for_monitor("wt-b", "/w/b", session_incarnation="$1:100")
    m._register_session_for_monitor("wt-gone", "/w/g", session_incarnation="$1:100")

    # wt-a + wt-b are live; wt-gone is not; a non-wt session is ignored.
    monkeypatch.setattr(
        m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100"), "wt-b": (0, "$1:100"), "other": (1, "$1:100")}
    )
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    calls = _capture_set(monkeypatch)

    ctx_done: set[str] = set()
    served = m._monitor_sweep("tmux", "TOK", "PFX", ctx_done)

    assert served == 2  # wt-a, wt-b
    assert not (reg / "wt-gone").exists()  # pruned
    for sess in ("wt-a", "wt-b"):
        assert (sess, "@aw_updater", "TOK") in calls  # won the election
        assert (sess, "@aw_updater_prefix", "PFX") in calls
        assert (sess, "@aw_ctx", "CTX") in calls  # identity once
        assert (sess, "@aw_seg", "SEG") in calls  # disposition
    assert ctx_done == {"wt-a", "wt-b"}
    # no work for the gone or non-wt sessions
    assert not any(s in ("wt-gone", "other") for s, _, _ in calls)


def test_sweep_reuses_project_config_cache_for_served_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    m._register_session_for_monitor("wt-b", "/w/b", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100"), "wt-b": (1, "$1:100")})

    def _activate(path: Any, *, force: Any=False) -> Any:
        m.cfg.set_active_project("proj")

    monkeypatch.setattr(m, "_activate_project_for_path", _activate)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_monitor_maybe_trigger_handoff_cutover", lambda *a, **k: None)
    monkeypatch.setattr(m, "_warm_list_cache_for_active_project", lambda **k: 0)
    monkeypatch.setattr(m.tracking, "list_records", lambda *a, **k: [])
    calls = _capture_set(monkeypatch)

    loads: dict[Any, Any] = {"n": 0}

    def _load_config_once(*args: Any, **kwargs: Any) -> Any:
        loads["n"] += 1
        return types.SimpleNamespace(machine="host")

    def _render_segment(*args: Any, **kwargs: Any) -> Any:
        m.cfg.load_config(include_control_plane_related_pr=False)
        return "SEG"

    cache_sessions: dict[str, ConfigCacheSession] = {}

    def _cache_for_project(project: str) -> Any:
        return cache_sessions.setdefault(project, ConfigCacheSession(ttl=60))

    monkeypatch.setattr(m.cfg, "_load_config_uncached", _load_config_once)
    monkeypatch.setattr(m, "_render_status_segment", _render_segment)

    clock: dict[Any, Any] = {"t": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])

    def _sweep() -> Any:
        return m._monitor_sweep(
            "tmux", "TOK", "PFX", set(), config_cache_for_project=_cache_for_project,
        )

    assert _sweep() == 2
    assert loads["n"] == 1
    assert ("wt-a", "@aw_seg", "SEG") in calls
    assert ("wt-b", "@aw_seg", "SEG") in calls

    clock["t"] += 30  # next sweep, still inside the 60 s TTL: same cache, no reload
    assert _sweep() == 2
    assert loads["n"] == 1

    clock["t"] += 61  # past the TTL: the next sweep reloads once
    assert _sweep() == 2
    assert loads["n"] == 2


def test_sweep_unions_managed_mux_cache_into_served_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Step 4: Manager-owned sessions join the served set via the managed-mux
    cache, so reconciliation sees the same union the writer loop serves."""
    from agent_worktrees import mux_link

    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    monkeypatch.setattr(
        m,
        "cfg",
        types.SimpleNamespace(
            set_active_project=lambda *_a, **_k: None,
            project_name=lambda: "unmanaged",
            active_project=lambda: "unmanaged",
            tracking_dir=lambda: tmp_path,
        ),
    )
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    calls = _capture_set(monkeypatch)
    observed: list[set[str]] = []
    pane_observed: list[tuple[str, str]] = []
    pushed: list[Any] = []
    monkeypatch.setattr(m.tracking, "find_worktree_id_by_cwd", lambda *a, **k: "wt-manager-owned")
    monkeypatch.setattr(
        m,
        "_publish_managed_session_status",
        lambda **kwargs: cast(Callable[..., Any], pushed.append)(kwargs)
        or (
            {"handled": True, "applied": True, "context_published": True}
            if kwargs["session_name"] == "wt-manager-owned"
            else None
        ),
        raising=False,
    )

    cache = mux_link.ManagedMuxCache()
    cache.apply_observation(
        {
            "project": "proj",
            "worktree_id": "wt-manager-owned",
            "worktree_path": "/w/managed",
            "mux_session": "wt-manager-owned",
            "mapping_revision": 1,
            "live": True,
        }
    )

    served = m._monitor_sweep(
        "tmux",
        "T",
        "P",
        set(),
        catalog_observer=observed.append,
        pane_observer=lambda session, path: pane_observed.append((session, path)),
        managed_mux_cache=cache,
    )

    assert served == 2
    assert observed == [{"wt-a", "wt-manager-owned"}]
    assert sorted(pane_observed) == [("wt-a", "/w/a"), ("wt-manager-owned", "/w/managed")]
    assert len(pushed) == 2
    assert any(
        item["session_name"] == "wt-manager-owned" and item["project"] == "proj"
        for item in pushed
    )
    assert not any(sess == "wt-manager-owned" for sess, _, _ in calls)


def test_sweep_without_managed_mux_cache_observes_only_the_direct_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    _capture_set(monkeypatch)
    observed: list[set[str]] = []

    m._monitor_sweep("tmux", "T", "P", set(), catalog_observer=observed.append)

    assert observed == [{"wt-a"}]  # unchanged when managed_mux_cache is None


def test_sweep_reports_vanished_mux_sessions_for_roster_republish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    m._register_session_for_monitor("wt-gone", "/w/gone", session_incarnation="$2:200")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    _capture_set(monkeypatch)
    ended: list[str] = []
    from agent_worktrees import resident_push

    monkeypatch.setattr(resident_push, "notify", ended.append)

    m._monitor_sweep("tmux", "T", "P", set())

    assert ended == ["/w/gone"]
    assert not (reg / "wt-gone").exists()

    ended.clear()
    m._monitor_sweep("tmux", "T", "P", set())

    assert ended == []  # a live session never reports; a pruned one reports once


def test_sweep_routes_manager_owned_status_through_mux_status_v1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import mux_link

    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    monkeypatch.setattr(
        m,
        "cfg",
        types.SimpleNamespace(
            set_active_project=lambda *_a, **_k: None,
            project_name=lambda: "proj",
            active_project=lambda: "proj",
            tracking_dir=lambda: tmp_path,
        ),
    )
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    monkeypatch.setattr(m.tracking, "find_worktree_id_by_cwd", lambda *a, **k: "wt-a")
    direct_calls = _capture_set(monkeypatch)
    pushed: list[Any] = []
    monkeypatch.setattr(
        m,
        "_publish_managed_session_status",
        lambda **kwargs: cast(Callable[..., Any], pushed.append)(kwargs) or {"handled": True, "applied": True, "context_published": True},
        raising=False,
    )

    cache = mux_link.ManagedMuxCache()
    cache.apply_observation(
        {
            "project": "proj",
            "worktree_id": "wt-a",
            "worktree_path": "/w/a",
            "mux_session": "wt-a",
            "mapping_revision": 1,
            "live": True,
        }
    )

    ctx_done: set[str] = set()
    served = m._monitor_sweep(
        "tmux",
        "TOK",
        "PFX",
        ctx_done,
        managed_mux_cache=cache,
    )

    assert served == 1
    assert direct_calls == []
    assert len(pushed) == 1
    assert pushed[0]["project"] == "proj"
    assert pushed[0]["session_name"] == "wt-a"
    assert pushed[0]["values"] == {
        "@aw_updater": "TOK",
        "@aw_updater_prefix": "PFX",
        "@aw_ctx": "CTX",
        "@aw_seg": "SEG",
    }
    assert "wt-a" in ctx_done


def test_sweep_prunes_manager_owned_registry_entries_from_the_unmanaged_lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = tmp_path / "reg"
    from agent_worktrees import mux_link

    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-managed", "/w/managed", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-managed": (1, "$1:100")})
    monkeypatch.setattr(
        m,
        "_monitor_mux_set",
        lambda *args, **kwargs: pytest.fail("manager-owned sessions must not fall back to direct mux writes"),
    )
    pushed: list[Any] = []
    monkeypatch.setattr(
        m,
        "_publish_managed_session_status",
        lambda **kwargs: cast(Callable[..., Any], pushed.append)(kwargs) or {"handled": True, "applied": True, "context_published": True},
        raising=False,
    )
    cache = mux_link.ManagedMuxCache()
    cache.apply_observation(
        {
            "project": "proj",
            "worktree_id": "wt-managed",
            "worktree_path": "/w/managed",
            "mux_session": "wt-managed",
            "mapping_revision": 1,
            "live": True,
        }
    )
    observed: list[set[str]] = []
    ended: list[str] = []
    from agent_worktrees import resident_push

    monkeypatch.setattr(resident_push, "notify", ended.append)

    served = m._monitor_sweep(
        "tmux",
        "TOK",
        "PFX",
        set(),
        catalog_observer=observed.append,
        managed_mux_cache=cache,
    )

    assert served == 1
    assert observed == [{"wt-managed"}]
    assert not (reg / "wt-managed").exists()
    assert ended == []  # handed to the manager while still live: not a deactivation
    assert len(pushed) == 1
    assert pushed[0]["session_name"] == "wt-managed"


def test_sweep_treats_stale_managed_cache_entries_as_unmanaged_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cache entry older than the freshness window no longer proves
    Manager ownership, so the direct lane resumes instead of freezing."""
    from agent_worktrees import mux_link

    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    monkeypatch.setattr(
        m,
        "cfg",
        types.SimpleNamespace(
            set_active_project=lambda *_a, **_k: None,
            project_name=lambda: "proj",
            active_project=lambda: "proj",
            tracking_dir=lambda: tmp_path,
        ),
    )
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    monkeypatch.setattr(m, "_publish_managed_session_status", lambda **kwargs: None, raising=False)
    direct_calls = _capture_set(monkeypatch)
    cache = mux_link.ManagedMuxCache()
    cache.apply_observation(
        {
            "project": "proj",
            "worktree_id": "wt-a",
            "worktree_path": "/w/a",
            "mux_session": "wt-a",
            "mapping_revision": 1,
            "live": True,
        }
    )
    for entry in cache._entries.values():
        entry["received_at"] = time.time() - mux_link.MAPPING_STALE_AFTER_SECONDS - 1

    served = m._monitor_sweep(
        "tmux",
        "TOK",
        "PFX",
        set(),
        managed_mux_cache=cache,
    )

    assert served == 1
    assert ("wt-a", "@aw_updater", "TOK") in direct_calls


def test_sweep_keeps_unmanaged_sessions_on_the_direct_writer_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero-provider fallback: unmanaged sessions stay on the direct writer."""
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    monkeypatch.setattr(
        m,
        "cfg",
        types.SimpleNamespace(
            set_active_project=lambda *_a, **_k: None,
            project_name=lambda: "proj",
            active_project=lambda: "proj",
            tracking_dir=lambda: tmp_path,
        ),
    )
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    direct_calls = _capture_set(monkeypatch)
    monkeypatch.setattr(m, "_publish_managed_session_status", lambda **kwargs: None, raising=False)

    served = m._monitor_sweep(
        "tmux",
        "TOK",
        "PFX",
        set(),
    )

    assert served == 1
    assert ("wt-a", "@aw_updater", "TOK") in direct_calls
    assert ("wt-a", "@aw_seg", "SEG") in direct_calls


def test_sweep_serves_manager_owned_sessions_without_direct_mux_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Step 4: Manager-owned sessions remain visible to session-catalog and
    pane-reaper observers even when their source is only the managed cache."""
    from agent_worktrees import mux_link

    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: tmp_path / "reg")
    monkeypatch.setattr(
        m,
        "cfg",
        types.SimpleNamespace(
            set_active_project=lambda *_a, **_k: None,
            project_name=lambda: "proj",
            active_project=lambda: "proj",
            tracking_dir=lambda: tmp_path,
        ),
    )
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    monkeypatch.setattr(m.tracking, "find_worktree_id_by_cwd", lambda *a, **k: "wt-manager-owned")
    monkeypatch.setattr(
        m,
        "_monitor_mux_set",
        lambda *args, **kwargs: pytest.fail("manager-owned sessions should not fall back to direct mux writes"),
    )
    monkeypatch.setattr(
        m,
        "_publish_managed_session_status",
        lambda **kwargs: {"handled": True, "applied": True, "context_published": True},
        raising=False,
    )
    cache = mux_link.ManagedMuxCache()
    cache.apply_observation(
        {
            "project": "proj",
            "worktree_id": "wt-manager-owned",
            "worktree_path": "/w/managed",
            "mux_session": "wt-manager-owned",
            "mapping_revision": 1,
            "live": True,
        }
    )
    observed: list[set[str]] = []
    pane_observed: list[tuple[str, str]] = []

    served = m._monitor_sweep(
        None,  # no mux_bin discovered on this host
        "T",
        "P",
        set(),
        catalog_observer=observed.append,
        pane_observer=lambda session, path: pane_observed.append((session, path)),
        managed_mux_cache=cache,
    )

    assert served == 1
    assert observed == []
    assert pane_observed == [("wt-manager-owned", "/w/managed")]


def test_sweep_invalidates_managed_cache_only_incarnation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import mux_link

    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: tmp_path / "reg")
    monkeypatch.setattr(
        m,
        "cfg",
        types.SimpleNamespace(
            set_active_project=lambda *_a, **_k: None,
            project_name=lambda: "proj",
            active_project=lambda: "proj",
            tracking_dir=lambda: tmp_path,
        ),
    )
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    monkeypatch.setattr(m.tracking, "find_worktree_id_by_cwd", lambda *a, **k: "wt-manager-owned")
    published_snapshots: list[Any] = []
    monkeypatch.setattr(
        m,
        "_publish_managed_session_status",
        lambda **kwargs: cast(Callable[..., Any], published_snapshots.append)(dict(kwargs["published"]))
        or {"handled": True, "applied": True, "context_published": True},
        raising=False,
    )

    cache = mux_link.ManagedMuxCache()
    cache.apply_observation(
        {
            "project": "proj",
            "worktree_id": "wt-manager-owned",
            "worktree_path": "/w/managed",
            "mux_session": "wt-manager-owned",
            "session_incarnation": "sess:2",
            "mapping_revision": 2,
            "live": True,
        }
    )
    ctx_done: set[Any] = {"wt-manager-owned"}
    published: dict[Any, Any] = {
        ("wt-manager-owned", "@aw_ctx"): "stale-ctx",
        ("wt-manager-owned", "@aw_seg"): "stale-seg",
    }
    incarnations: dict[Any, Any] = {"wt-manager-owned": "sess:1"}

    served = m._monitor_sweep(
        None,
        "T",
        "P",
        ctx_done,
        published=published,
        incarnations=incarnations,
        managed_mux_cache=cache,
    )

    assert served == 1
    assert published_snapshots == [{}]
    assert "wt-manager-owned" in ctx_done
    assert incarnations["wt-manager-owned"] == "sess:2"


def test_sweep_uses_direct_incarnation_when_managed_entry_omits_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import mux_link

    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: tmp_path / "reg")
    monkeypatch.setattr(
        m,
        "cfg",
        types.SimpleNamespace(
            set_active_project=lambda *_a, **_k: None,
            project_name=lambda: "proj",
            active_project=lambda: "proj",
            tracking_dir=lambda: tmp_path,
        ),
    )
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-manager-owned": (1, "sess:2")})
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    monkeypatch.setattr(m.tracking, "find_worktree_id_by_cwd", lambda *a, **k: "wt-manager-owned")
    published_snapshots: list[Any] = []
    monkeypatch.setattr(
        m,
        "_publish_managed_session_status",
        lambda **kwargs: cast(Callable[..., Any], published_snapshots.append)(dict(kwargs["published"]))
        or {"handled": True, "applied": True, "context_published": True},
        raising=False,
    )

    cache = mux_link.ManagedMuxCache()
    cache.apply_observation(
        {
            "project": "proj",
            "worktree_id": "wt-manager-owned",
            "worktree_path": "/w/managed",
            "mux_session": "wt-manager-owned",
            "mapping_revision": 2,
            "live": True,
        }
    )
    ctx_done: set[Any] = {"wt-manager-owned"}
    published: dict[Any, Any] = {
        ("wt-manager-owned", "@aw_ctx"): "stale-ctx",
        ("wt-manager-owned", "@aw_seg"): "stale-seg",
    }
    incarnations: dict[Any, Any] = {"wt-manager-owned": "sess:1"}

    served = m._monitor_sweep(
        "tmux",
        "T",
        "P",
        ctx_done,
        published=published,
        incarnations=incarnations,
        managed_mux_cache=cache,
    )

    assert served == 1
    assert published_snapshots == [{}]
    assert incarnations["wt-manager-owned"] == "sess:2"


def test_sweep_prefers_live_managed_entry_when_session_names_collide(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import mux_link

    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: tmp_path / "reg")
    monkeypatch.setattr(
        m,
        "cfg",
        types.SimpleNamespace(
            set_active_project=lambda *_a, **_k: None,
            project_name=lambda: "proj-live",
            active_project=lambda: "proj-live",
            tracking_dir=lambda: tmp_path,
        ),
    )
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    monkeypatch.setattr(m.tracking, "find_worktree_id_by_cwd", lambda path, **_k: "wt-live" if path == "/w/live" else "wt-dead")
    pushed: list[Any] = []
    monkeypatch.setattr(
        m,
        "_publish_managed_session_status",
        lambda **kwargs: cast(Callable[..., Any], pushed.append)((kwargs["project"], kwargs["path"], kwargs["session_name"]))
        or {"handled": True, "applied": True, "context_published": True},
        raising=False,
    )

    cache = mux_link.ManagedMuxCache()
    cache.apply_observation(
        {
            "project": "proj-live",
            "worktree_id": "wt-live",
            "worktree_path": "/w/live",
            "mux_session": "wt-shared",
            "mapping_revision": 1,
            "live": True,
        }
    )
    cache.apply_observation(
        {
            "project": "proj-dead",
            "worktree_id": "wt-dead",
            "worktree_path": "/w/dead",
            "mux_session": "wt-shared",
            "mapping_revision": 5,
            "live": False,
        }
    )
    pane_observed: list[Any] = []

    served = m._monitor_sweep(
        None,
        "T",
        "P",
        set(),
        pane_observer=lambda session, path: pane_observed.append((session, path)),
        managed_mux_cache=cache,
    )

    assert served == 1
    assert pane_observed == [("wt-shared", "/w/live")]
    assert pushed == [("proj-live", "/w/live", "wt-shared")]


def test_sweep_ctx_rendered_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    calls = _capture_set(monkeypatch)

    ctx_done: set[str] = set()
    m._monitor_sweep("tmux", "T", "P", ctx_done)
    m._monitor_sweep("tmux", "T", "P", ctx_done)  # second pass

    ctx_sets = [c for c in calls if c[1] == "@aw_ctx"]
    seg_sets = [c for c in calls if c[1] == "@aw_seg"]
    assert len(ctx_sets) == 1  # identity: once
    assert len(seg_sets) == 2  # disposition: every pass


def test_sweep_reuses_segment_and_skips_unchanged_mux_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m.git_ops, "_windows_observation", lambda: False)
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_warm_list_cache_for_active_project", lambda **kw: 0)
    calls = _capture_set(monkeypatch)

    class Cache:
        count = 0

        def get(self: Any, path: Any) -> Any:
            self.count += 1
            return "SEG"

    cache = Cache()
    published: dict[Any, Any] = {}
    ctx_done: set[Any] = set()
    m._monitor_sweep("tmux", "T", "P", ctx_done, segment_cache=cache, published=published)
    m._monitor_sweep("tmux", "T", "P", ctx_done, segment_cache=cache, published=published)

    assert cache.count == 2
    assert [call for call in calls if call[1] == "@aw_seg"] == [("wt-a", "@aw_seg", "SEG")]


def test_sweep_reuses_session_project_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m.git_ops, "_windows_observation", lambda: False)
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_warm_list_cache_for_active_project", lambda **kw: 0)
    monkeypatch.setattr(m, "_monitor_mux_set", lambda *a, **k: True)
    activations: list[Any] = []

    def activate(path: Any, *, force: Any) -> Any:
        activations.append((path, force))
        m.cfg.set_active_project("repo-a")

    monkeypatch.setattr(m, "_activate_project_for_path", activate)

    class Cache:
        def get(self: Any, path: Any) -> Any:
            assert m.cfg.active_project() == "repo-a"
            return "SEG"

    prior = m.cfg.active_project()
    projects: dict[Any, Any] = {}
    try:
        m._monitor_sweep("tmux", "T", "P", set(), segment_cache=Cache(), session_projects=projects)
        m._monitor_sweep("tmux", "T", "P", set(), segment_cache=Cache(), session_projects=projects)
    finally:
        m.cfg.set_active_project(prior)

    assert activations == [("/w/a", True)]
    assert projects == {m.os.path.normcase(m.os.path.realpath("/w/a")): "repo-a"}


def test_sweep_skips_invalid_paths_when_pruning_project_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = tmp_path / "reg"
    reg.mkdir()
    (reg / "wt-a").write_text("bad\0path", encoding="utf-8")
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_monitor_mux_set", lambda *a, **k: True)
    monkeypatch.setattr(m, "_warm_list_cache_for_active_project", lambda **kw: 0)
    projects: dict[Any, Any] = {"stale": "repo-a"}

    assert (
        m._monitor_sweep(
            "tmux", "T", "P", set(), segment_cache=object(), session_projects=projects
        )
        == 0
    )
    assert projects == {}


def test_sweep_retries_failed_mux_publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    monkeypatch.setattr(m, "_warm_list_cache_for_active_project", lambda **kw: 0)
    attempts: list[Any] = []

    def publish(mux: Any, session: Any, option: Any, value: Any) -> Any:
        attempts.append((session, option, value))
        return len(attempts) > 4

    monkeypatch.setattr(m, "_monitor_mux_set", publish)
    published: dict[Any, Any] = {}
    m._monitor_sweep("tmux", "T", "P", set(), published=published)
    assert published == {}
    m._monitor_sweep("tmux", "T", "P", set(), published=published)
    assert len(attempts) == 8


def test_sweep_republishes_for_recreated_mux_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    incarnation: list[Any] = ["$1:100"]
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, incarnation[0])})
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    monkeypatch.setattr(m, "_warm_list_cache_for_active_project", lambda **kw: 0)
    calls = _capture_set(monkeypatch)
    published: dict[Any, Any] = {}
    incarnations: dict[Any, Any] = {}
    ctx_done: set[Any] = set()

    m._monitor_sweep("tmux", "T", "P", ctx_done, published=published, incarnations=incarnations)
    incarnation[0] = "$2:200"
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$2:200")
    m._monitor_sweep("tmux", "T", "P", ctx_done, published=published, incarnations=incarnations)

    assert len([call for call in calls if call[1] == "@aw_seg"]) == 2
    assert len([call for call in calls if call[1] == "@aw_ctx"]) == 2


@pytest.mark.parametrize("bounded_windows", [False, True])
def test_segment_cache_throttles_and_invalidates(monkeypatch: pytest.MonkeyPatch, bounded_windows: Any) -> None:
    monkeypatch.setattr(m.git_ops, "_windows_observation", lambda: bounded_windows)
    monkeypatch.setattr(m.cfg, "project_name",
                        lambda: "fixture" if bounded_windows else pytest.fail("legacy required project"))
    renders: list[Any] = []
    lookups: list[Any] = []
    monkeypatch.setattr(
        m,
        "_find_record_for_path",
        lambda path: cast(Callable[..., Any], lookups.append)(path) or None,
    )
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(
        m,
        "_render_status_segment",
        lambda path, **kwargs: cast(Callable[..., Any], renders.append)(path) or f"SEG-{len(renders)}",
    )
    cache = m._StatusSegmentCache(ttl=60)
    assert cache.get("/w/a") == "SEG-1"
    assert cache.get("/w/a") == "SEG-1"
    cache.invalidate("/w/a/src")
    assert cache.get("/w/a") == "SEG-2"
    assert renders == ["/w/a", "/w/a"]
    assert lookups == ["/w/a", "/w/a"]


@pytest.mark.parametrize("bounded_windows", [False, True])
def test_segment_cache_reuses_canonical_target_before_record_lookup(monkeypatch: pytest.MonkeyPatch, bounded_windows: Any) -> None:
    monkeypatch.setattr(m.git_ops, "_windows_observation", lambda: bounded_windows)
    monkeypatch.setattr(m.cfg, "project_name",
                        lambda: "fixture" if bounded_windows else pytest.fail("legacy required project"))
    lookups: list[Any] = []
    renders: list[Any] = []
    monkeypatch.setattr(
        m,
        "_find_record_for_path",
        lambda path: cast(Callable[..., Any], lookups.append)(path) or types.SimpleNamespace(worktree_path="/w/a"),
    )
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(
        m,
        "_render_status_segment",
        lambda path, **kwargs: cast(Callable[..., Any], renders.append)(path) or f"SEG-{len(renders)}",
    )
    cache = m._StatusSegmentCache(ttl=60)

    assert cache.get("/w/a/src") == "SEG-1"
    assert cache.get("/w/a/src") == "SEG-1"
    assert cache.get("/w/a") == "SEG-1"
    assert lookups == ["/w/a/src"]

    cache.invalidate("/w/a/src/file.py")
    assert cache.get("/w/a/src") == "SEG-2"
    assert lookups == ["/w/a/src", "/w/a/src"]
    assert renders == ["/w/a", "/w/a"]


@pytest.mark.parametrize("bounded_windows", [False, True])
def test_segment_cache_get_works_without_full_command_surface_loaded(monkeypatch: pytest.MonkeyPatch, bounded_windows: Any) -> None:
    """Real-bug regression (#4341): resident status-monitor's fast-dispatch
    path never calls `_load_full_command_surface()`, so the bare
    `_find_record_for_path`/`_render_status_segment` globals this method used
    to reference directly were never bound there -- a `NameError` silently
    swallowed by `_monitor_sweep`'s blanket `except Exception: pass`,
    rendering every managed session's status segment "" forever. This suite's
    own conftest always pre-loads the full surface (unlike production), which
    is exactly why this went unnoticed -- delete the bare globals to
    reproduce the real unloaded state, and confirm `.get()` still resolves
    correctly via the `status_bar_cli` import + `_self_override`."""
    monkeypatch.setattr(m.git_ops, "_windows_observation", lambda: bounded_windows)
    monkeypatch.setattr(m.cfg, "project_name",
                        lambda: "fixture" if bounded_windows else pytest.fail("legacy required project"))
    from agent_worktrees import status_bar_cli

    monkeypatch.delattr(m, "_find_record_for_path", raising=False)
    monkeypatch.delattr(m, "_render_status_segment", raising=False)
    monkeypatch.setattr(status_bar_cli, "_find_record_for_path", lambda path: None)
    monkeypatch.setattr(
        status_bar_cli, "_render_status_segment", lambda path, **kwargs: "REAL-SEGMENT"
    )
    cache = m._StatusSegmentCache(ttl=60)
    assert cache.get("/w/unloaded") == "REAL-SEGMENT"


@pytest.mark.parametrize("bounded_windows", [False, True])
def test_resident_pre_hook_does_not_acquire_project(monkeypatch: pytest.MonkeyPatch, bounded_windows: Any) -> None:
    monkeypatch.setattr(m.git_ops, "_windows_observation", lambda: bounded_windows)
    prior = m.cfg.active_project()
    seen: list[Any] = []

    class Policy:
        def pre(self: Any, payload: Any) -> Any:
            seen.append(m.cfg.active_project())
            return {}

    monkeypatch.setattr(
        m,
        "_activate_project_for_path",
        lambda cwd, force: pytest.fail("preToolUse must not resolve a project"),
    )
    try:
        m.cfg.set_active_project("prior-project")
        result = m._resident_hook_decision(
            "preToolUse",
            {"cwd": "/w/a", "toolName": "view"},
            segment_cache=m._StatusSegmentCache(),
            policy=Policy(),
        )
        assert result == {}
        assert seen == ["prior-project"]
        assert m.cfg.active_project() == "prior-project"
    finally:
        m.cfg.set_active_project(prior)


def test_hook_mutation_targets_are_target_aware() -> None:
    policy = m._ResidentHookPolicy(m._load_hook_client_module())
    assert policy.mutation_targets(
        {
            "toolName": "edit",
            "cwd": "/w/a",
            "toolArgs": {"path": "/w/b/file.py"},
        }
    ) == ["/w/b/file.py"]
    assert (
        policy.mutation_targets(
            {
                "toolName": "powershell",
                "cwd": "/w/a",
                "toolArgs": {"command": "git status --short"},
            }
        )
        == []
    )
    assert (
        policy.mutation_targets(
            {
                "toolName": "powershell",
                "cwd": "/w/a",
                "toolArgs": {"command": "git commit -m test"},
            }
        )
        is None
    )


@pytest.mark.parametrize("args,mutates", [
    ({"command": "git -c core.quotepath=false --no-pager commit -m test"}, True),
    ({"command": "git --git-dir=repo/.git --work-tree=repo reset --hard"}, True),
    ({"command": "git pull --ff-only"}, True),
    ({"command": "git fetch origin"}, True),
    ({"command": "git branch new-branch"}, True),
    ({"command": "git branch --show-current"}, False),
    ({"command": "git --no-pager merge-base HEAD origin/main"}, False),
    ({"command": "git -c core.quotepath=false status --short"}, False),
    ({"command": "Write-Output 'git commit; Set-Content x value'"}, False),
    ({"command": "git status > report.txt"}, True),
    ({"command": "Write-Output $(git -c core.quotepath=false commit -m test)"}, True),
    ({"command": "cd repo; git --no-pager switch branch"}, True),
    ('{"command":"Set-Content file value"}', True),
    ("git --no-pager checkout branch", True),
    ({"command": [], "cmd": "git commit -m test"}, True),
    ({"command": ["not-a-command"]}, True),
])
def test_shell_mutation_reuses_argument_and_git_owners(args: Any, mutates: Any) -> None:
    policy = m._ResidentHookPolicy(m._load_hook_client_module())
    seen: list[Any] = []
    cache = types.SimpleNamespace(
        invalidate=lambda path: pytest.fail("shell targets remain conservative"),
        invalidate_all=lambda: seen.append("all"),
    )
    assert m._resident_hook_decision(
        "shellToolMutation", {"toolName": "powershell", "toolArgs": args},
        policy=policy, segment_cache=cache,
    ) == {}
    assert seen == (["all"] if mutates else [])


@pytest.mark.parametrize("payload", [
    {"toolName": "edit"}, {"toolName": ["powershell"]}, {},
    {"toolName": "powershell", "toolCalls": []},
])
def test_shell_mutation_rejects_wrong_tool_and_batch_before_effects(payload: Any) -> None:
    from agent_worktrees.hook_ipc import HookUnavailable

    with pytest.raises(HookUnavailable):
        m._resident_hook_decision(
            "shellToolMutation", payload, policy=object(), segment_cache=object(),
        )


@pytest.mark.parametrize("tool,command,mutates", [
    ("terminal", "git log --format=$(git commit -m test)", True),
    ("run_command", "Write-Output 'Set-Content file value'", True),
    ("shell", "git status --short", False),
    ("cmd", "echo ${HOME}", False),
])
def test_ambiguous_shell_aliases_retain_original_occurrence_semantics(tool: Any, command: Any, mutates: Any) -> None:
    policy = m._ResidentHookPolicy(m._load_hook_client_module())
    assert policy.mutation_targets(
        {"toolName": tool, "toolArgs": {"command": command}},
    ) == (None if mutates else [])


@pytest.mark.parametrize("tool,args,paths", [
    ("multi_edit", {"edits": [{"file_path": "one"}, {"path": "two"}]}, ["one", "two"]),
    ("apply_patch", {"input": "*** Update File: one\n*** Move to: two\n*** Delete File: three\n"},
     ["one", "two", "three"]),
    ("edit", '{"filePath":"one","target_file":"two"}', ["one", "two"]),
    ("edit", {"path": ["not-a-path"]}, []),
])
def test_native_mutation_uses_all_original_write_targets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: Any, args: Any, paths: Any) -> None:
    policy = m._ResidentHookPolicy(m._load_hook_client_module())
    seen: list[Any] = []
    cache = types.SimpleNamespace(
        invalidate=lambda path: seen.append(path),
        invalidate_all=lambda: pytest.fail("known targets must not invalidate everything"),
    )
    monkeypatch.setattr(m._StatusSegmentCache, "activate_hook_project",
                        lambda *args: pytest.fail("invalidation must not discover projects"))
    assert m._resident_hook_decision(
        "nativeToolMutation",
        {"toolName": tool, "cwd": str(tmp_path / "other"), "workingDirectory": str(tmp_path), "toolArgs": args},
        policy=policy, segment_cache=cache,
    ) == {}
    assert seen == ([str(tmp_path / path) for path in paths] if paths else [str(tmp_path)])


def test_native_mutation_rejects_non_native_and_batches_before_effects() -> None:
    from agent_worktrees.hook_ipc import HookUnavailable

    for payload in (
        {"toolName": "powershell", "toolArgs": {"command": "git commit"}},
        {"toolName": "edit", "toolCalls": []}, {"toolName": ["edit"]}, {},
    ):
        with pytest.raises(HookUnavailable):
            m._resident_hook_decision(
                "nativeToolMutation", payload, policy=object(), segment_cache=object(),
            )

@pytest.mark.parametrize("calls", [
    None, {}, [], [None], [{"name": []}], [{"name": ""}],
    [{"name": "edit"}, None],
    [{"name": "edit"}, {"name": "powershell", "args": {"command": "git commit"}}],
    [{"name": "edit"}, {"name": "view", "cwd": "other"}],
    [{"name": "edit"}] * 129,
])
def test_native_batch_rejects_entire_unsupported_event_before_effects(calls: Any) -> None:
    from agent_worktrees.hook_ipc import HookUnavailable

    with pytest.raises(HookUnavailable):
        m._resident_hook_decision(
            "nativeToolBatchMutation", {"toolCalls": calls},
            policy=m._ResidentHookPolicy(m._load_hook_client_module()),
            segment_cache=object(),
        )


@pytest.mark.parametrize("case", ["targets", "reads", "unknown", "overflow"])
def test_native_batch_reuses_original_normalization_and_bounded_targets(tmp_path: Path, case: Any) -> None:
    calls: list[Any] = [
        {"name": "view", "args": {"path": "not-a-write"}},
        {"name": "multi_edit", "args": {"edits": [{"path": "one"}, {"path": "two"}]}},
        {"name": "apply_patch", "args": "*** Update File: two\n*** Move to: three\n"},
        {"name": "edit", "args": '{"path":"three","target_file":"four"}'},
    ]
    expected = [str(tmp_path / name) for name in ("one", "two", "three", "four")]
    if case == "reads":
        calls = calls[:1]
        expected = []
    elif case == "unknown":
        calls = [{"name": "edit", "args": {"path": ["not-a-path"]}}]
        expected = [str(tmp_path)]
    elif case == "overflow":
        calls = [
            {"name": "multi_edit", "args": {"files": [{"path": f"file-{i}"} for i in range(128)]}},
            {"name": "edit", "args": {"path": "overflow"}},
        ]
        expected = ["all"]
    invalidated: list[Any] = []
    cache = types.SimpleNamespace(
        invalidate=lambda path: invalidated.append(path),
        invalidate_all=lambda: invalidated.append("all"),
    )
    assert m._resident_hook_decision(
        "nativeToolBatchMutation", {
            "cwd": str(tmp_path / "other"), "workingDirectory": str(tmp_path),
            "toolCalls": calls,
        },
        policy=m._ResidentHookPolicy(m._load_hook_client_module()), segment_cache=cache,
    ) == {}
    assert invalidated == expected


@pytest.mark.parametrize("case", ["targets", "reads", "shell-write", "unknown", "overflow"])
def test_mixed_batch_reuses_original_normalization_and_classifiers(tmp_path: Path, case: Any) -> None:
    calls: list[Any] = [
        {"name": "view", "args": {"path": "read-only"}},
        {"name": "powershell", "args": '{"command":"git --no-pager status --short"}'},
        {"name": "multi_edit", "args": {"edits": [{"path": "one"}, {"path": "two"}]}},
        {"name": "apply_patch", "args": "*** Update File: two\n*** Move to: three\n"},
    ]
    expected = [str(tmp_path / name) for name in ("one", "two", "three")]
    if case == "reads":
        calls = calls[:2]
        expected = []
    elif case in {"shell-write", "unknown"}:
        command: Any = "git pull --ff-only" if case == "shell-write" else []
        calls[1]["args"] = {"command": command}
        expected = ["all"]
    elif case == "overflow":
        calls[2]["args"] = {"files": [{"path": f"file-{i}"} for i in range(128)]}
        expected = ["all"]
    invalidated: list[Any] = []
    cache = types.SimpleNamespace(
        invalidate=lambda path: invalidated.append(path),
        invalidate_all=lambda: invalidated.append("all"),
    )
    assert m._resident_hook_decision(
        "mixedToolBatchMutation", {
            "cwd": str(tmp_path / "other"), "workingDirectory": str(tmp_path),
            "toolName": "unknown-outer-metadata", "toolCalls": calls,
        }, policy=m._ResidentHookPolicy(m._load_hook_client_module()), segment_cache=cache,
    ) == {}
    assert invalidated == expected


@pytest.mark.parametrize("tail", [
    None, {"name": "unknown"}, {"name": ["powershell"]},
    {"name": "powershell", "cwd": "other"},
])
def test_mixed_batch_validates_entire_event_before_classification(monkeypatch: pytest.MonkeyPatch, tail: Any) -> None:
    from agent_worktrees.hook_ipc import HookUnavailable

    policy = m._ResidentHookPolicy(m._load_hook_client_module())
    monkeypatch.setattr(policy, "mutation_targets", lambda *_a: pytest.fail("partial batch classification"))
    with pytest.raises(HookUnavailable):
        m._resident_hook_decision(
            "mixedToolBatchMutation", {"toolCalls": [
                {"name": "powershell", "args": {"command": "git commit -m test"}}, tail,
            ]}, policy=policy, segment_cache=object(),
        )


@pytest.mark.parametrize("tool", ["edit", "powershell"])
def test_legacy_post_batch_metadata_preserves_outer_mutation_and_advice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: Any) -> None:
    policy = m._ResidentHookPolicy(m._load_hook_client_module())
    payload: dict[Any, Any] = {
        "cwd": str(tmp_path), "toolName": tool,
        "toolArgs": {"path": "one"} if tool == "edit" else {"command": "git commit -m test"},
        "toolCalls": [{"name": "powershell"}, None],
    }
    invalidated: list[Any] = []
    advised: list[Any] = []
    cache = types.SimpleNamespace(
        activate_hook_project=lambda *args: None,
        invalidate=lambda path: invalidated.append(path),
        invalidate_all=lambda: invalidated.append("all"),
    )
    monkeypatch.setattr(policy, "post", lambda event, deadline: cast(Callable[..., Any], advised.append)(event) or {
        "additionalContext": "legacy advice",
    })
    monkeypatch.setattr(m, "_bind_nudge_decision", lambda *args, **kwargs: {})
    assert m._resident_hook_decision(
        "postToolUse", payload, policy=policy, segment_cache=cache,
    ) == {"additionalContext": "legacy advice"}
    assert advised == [payload]
    assert invalidated == ([str(tmp_path / "one")] if tool == "edit" else ["all"])


def test_anchor_policy_cache_reloads_when_registry_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = tmp_path / "repos.yaml"
    registry.write_text("one", encoding="utf-8")
    selected_root = tmp_path / "selected"
    seen_roots: list[Any] = []
    monkeypatch.setattr(
        "agent_worktrees.registry_paths.registry_root",
        lambda: selected_root,
    )

    class Anchor:
        calls = 0

        @staticmethod
        def _repos_yaml(root: Any) -> Any:
            seen_roots.append(root)
            return registry

        @classmethod
        def load_worktree_anchors(cls: Any, root: Any) -> Any:
            seen_roots.append(root)
            cls.calls += 1
            return [{"name": str(cls.calls), "path": "/repo"}]

    class Client:
        @staticmethod
        def _load_sibling(name: Any) -> Any:
            return Anchor

    policy = m._ResidentHookPolicy(Client())
    assert policy.anchors()[0]["name"] == "1"
    assert policy.anchors()[0]["name"] == "1"
    registry.write_text("two-two", encoding="utf-8")
    assert policy.anchors()[0]["name"] == "2"
    assert seen_roots and set(seen_roots) == {selected_root}


def test_load_hook_client_module_prefers_selected_runtime_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = tmp_path / "cell-runtime"
    target = runtime / "bin" / "hook_client.py"
    target.parent.mkdir(parents=True)
    target.write_text("SELECTED = 'cell-runtime'\n", encoding="utf-8")
    monkeypatch.setattr(m.cfg, "install_dir", lambda: runtime)

    module = m._load_hook_client_module()

    assert module is not None
    assert module.SELECTED == "cell-runtime"


def test_resident_agent_bridge_policy_denies_guarded_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import guarded_anchors, registry_paths

    control = tmp_path / "control"
    guarded = tmp_path / "guarded"
    (control / ".git").mkdir(parents=True)
    (guarded / ".git").mkdir(parents=True)
    for root in (control, guarded):
        (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        (root / ".git" / "objects").mkdir()
        (root / ".git" / "refs").mkdir()
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    reader = guarded_anchors._reader()
    registry = tmp_path / ".agent-worktrees"
    monkeypatch.setattr(registry_paths, "registry_root", lambda: registry)
    path = reader.map_path(control, registry)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "schema": reader.SCHEMA, "version": reader.VERSION,
        "source_root": reader.canonical(control), "registry_root": reader.canonical(registry),
        "source_identity": reader.repository_identity(control),
        "inventory_authority": "complete", "generation": "fixture",
        "roots": [{
            "name": "guarded", "delegate": "agent-bridge", "path": str(guarded),
            "locus": {"preferred": "machine:worker", "machines": ["worker"]},
            "identity": reader.repository_identity(guarded),
        }],
    }))

    hook_client = m._load_hook_client_module()
    assert hook_client is not None
    policy = m._ResidentHookPolicy(hook_client)
    monkeypatch.setattr(policy, "anchors", lambda: [])
    decision = policy.pre(
        {
            "toolName": "edit",
            "cwd": str(control),
            "toolArgs": {"path": str(guarded / "file.py")},
        }
    )
    assert decision["permissionDecision"] == "deny"
    assert "agent-bridge send worker" in decision["permissionDecisionReason"]


def test_sweep_warms_list_cache_once_per_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/p1/a", session_incarnation="$1:100")
    m._register_session_for_monitor("wt-b", "/p1/b", session_incarnation="$1:100")
    m._register_session_for_monitor("wt-c", "/p2/c", session_incarnation="$1:100")
    monkeypatch.setattr(
        m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100"), "wt-b": (1, "$1:100"), "wt-c": (1, "$1:100")}
    )

    project_by_path: dict[Any, Any] = {"/p1/a": "p1", "/p1/b": "p1", "/p2/c": "p2"}

    def _activate(path: Any, *, force: Any) -> Any:
        m.cfg.set_active_project(project_by_path[path])

    warmed: list[str] = []
    monkeypatch.setattr(m, "_activate_project_for_path", _activate)
    monkeypatch.setattr(
        m,
        "_warm_list_cache_for_active_project",
        lambda **kw: cast(Callable[..., Any], warmed.append)(m.cfg.project_name()) or 1,
    )
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    _capture_set(monkeypatch)

    assert m._monitor_sweep("tmux", "T", "P", set()) == 3
    assert sorted(warmed) == ["p1", "p2"]


def test_sweep_publishes_each_served_session_to_pane_reconciler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    m._register_session_for_monitor("wt-b", "/w/b", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux: {"wt-a": (1, "$1:100"), "wt-b": (1, "$1:100")})
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    monkeypatch.setattr(m, "_warm_list_cache_for_active_project", lambda **kw: 0)
    _capture_set(monkeypatch)
    observed: list[tuple[str, str]] = []

    assert (
        m._monitor_sweep(
            "tmux",
            "T",
            "P",
            set(),
            pane_observer=lambda session, path: observed.append((session, path)),
        )
        == 2
    )
    assert sorted(observed) == [("wt-a", "/w/a"), ("wt-b", "/w/b")]


def test_sweep_picker_root_keeps_project_warm_without_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: tmp_path / "reg")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {})
    warmed: list[str] = []
    monkeypatch.setattr(
        m,
        "_warm_list_cache_for_active_project",
        lambda **kw: cast(Callable[..., Any], warmed.append)(m.cfg.project_name()) or 1,
    )

    served = m._monitor_sweep("tmux", "T", "P", set(), picker_projects={"picker-project"})

    assert served == 0
    assert warmed == ["picker-project"]


def test_sweep_without_mux_preserves_registered_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a")
    monkeypatch.setattr(m, "_warm_list_cache_for_active_project", lambda **kw: 0)

    assert m._monitor_sweep(None, "T", "P", set()) == 0
    assert (reg / "wt-a").exists()


def test_sweep_transient_mux_failure_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    # None == the mux couldn't be enumerated -> transient; must NOT prune/exit.
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: None)
    calls = _capture_set(monkeypatch)

    assert m._monitor_sweep("tmux", "T", "P", set()) == -1
    assert calls == []
    assert (reg / "wt-a").exists()  # registry untouched


@pytest.mark.parametrize("stdout,stderr", [
    ("wt-other:1:$1:100\nmalformed\n", ""),
    ("wt-other:1:$1:100\nwt-other:2:$2:200\n", ""),
    ("", "one server could not be queried"),
])
def test_sweep_incomplete_native_listing_preserves_registry_and_roster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stdout: Any, stderr: Any,
) -> None:
    import subprocess

    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(status_monitor_runtime, "_core_helper", lambda _name, local: local)
    monkeypatch.setattr(m, "_monitor_list_sessions", status_monitor_runtime._monitor_list_sessions)
    monkeypatch.setattr(
        subprocess, "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, stdout, stderr),
    )
    failures: list[Any] = []
    assert m._monitor_sweep(
        "tmux", "T", "P", set(),
        roster_publisher=lambda: pytest.fail("partial observation published current rows"),
        roster_failure=failures.append,
    ) == -1
    assert (reg / "wt-a").read_text() == "/w/a"
    assert failures


def test_sweep_mux_failure_labels_all_published_and_initial_demanded_rosters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees.worktrees_runtime import WorktreesRuntime

    owner = WorktreesRuntime(tmp_path / "current.sqlite3")
    owner.activate()
    for project in ("one", "two"):
        owner.publish(project, [{"id": project}], observed_at=1)
    request: dict[Any, Any] = {"contract_version": 1, "project": "cold"}
    assert owner.handle(request)["error"]["code"] == "unready"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: tmp_path / "reg")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda _: None)
    try:
        assert m._monitor_sweep(
            "tmux", "T", "P", set(),
            roster_publisher=lambda: pytest.fail("failed mux pass published current rows"),
            roster_failure=owner.producer_failed,
        ) == -1
        for project in ("one", "two"):
            result = owner.handle({**request, "project": project})
            assert result["worktrees"] == [{"platform": m.cfg.detect_platform(), "id": project}]
            assert result["availability"] == {
                "status": "stale", "reason": "mux-session enumeration unavailable",
            }
        assert owner.handle(request)["error"]["message"] == "mux-session enumeration unavailable"
    finally:
        owner.shutdown()


@pytest.mark.parametrize("present", [False, True])
def test_psmux_sweep_publishes_independent_rosters_without_probing_or_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, present: Any,
) -> None:
    import subprocess
    from agent_remote_driver import mux_observation

    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(status_monitor_runtime, "_core_helper", lambda _name, local: local)
    monkeypatch.setattr(m, "_monitor_list_sessions", status_monitor_runtime._monitor_list_sessions)
    monkeypatch.setattr(mux_observation, "list_psmux", lambda: {
        "wt-b": getattr(mux_observation, "Observation")("present", clients=2, incarnation="$2:101"),
    } if present else None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("passive PSMux execution"))
    projects: list[Any] = []
    catalogs: list[Any] = []
    assert m._monitor_sweep(
        "psmux", "T", "P", set(), picker_projects={"project"},
        catalog_observer=catalogs.append,
        roster_publisher=lambda: projects.append(m.cfg.project_name()),
        roster_failure=lambda _: pytest.fail("independent roster marked failed"),
    ) == (1 if present else -1)
    assert projects == ["project"]
    assert catalogs == ([{"wt-b"}] if present else [])
    assert (reg / "wt-a").read_text() == "/w/a"


def test_psmux_sweep_isolates_project_publication_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: tmp_path)
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda _: None)
    projects: list[Any] = []

    def publish() -> Any:
        project = m.cfg.project_name()
        projects.append(project)
        if project == "a-broken":
            raise ValueError("synthetic failed publication")

    assert m._monitor_sweep(
        "psmux", "T", "P", set(), picker_projects={"a-broken", "b-ready"},
        roster_publisher=publish,
    ) == -1
    assert projects == ["a-broken", "b-ready"]
    assert "a-broken" in capsys.readouterr().err


def _wire_monitor_handoff_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    monkeypatch.setattr(m, "_warm_list_cache_for_active_project", lambda **kw: 0)
    monkeypatch.setattr(
        m,
        "_find_record_for_path",
        lambda path: types.SimpleNamespace(
            worktree_id="a",
            handoffs=[
                types.SimpleNamespace(
                    token="handoff-1",
                    predecessor="session-1",
                    candidate=None,
                    successor=None,
                    live_cutover=True,
                )
            ],
            pending_handoffs=[
                types.SimpleNamespace(
                    token="handoff-1",
                    predecessor="session-1",
                    candidate=None,
                    successor=None,
                    live_cutover=True,
                )
            ],
        ),
    )
    _capture_set(monkeypatch)


@pytest.mark.parametrize(
    "handoffs",
    [
        [],
        [{"token": "manual", "live_cutover": False}],
        [{"token": "candidate", "candidate": "session-2"}],
        [{"token": "successor", "successor": "session-2"}],
        [{"token": "  "}],
        [{"token": "manual", "live_cutover": False}, {"token": "done", "successor": "session-2"}],
    ],
)
def test_monitor_pending_handoff_request_idle_skips_history(handoffs: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("an idle handoff queue must not read history, request files or claims")

    monkeypatch.setattr(m.activity, "read_events", forbidden)
    monkeypatch.setattr(m.sessions_pane_retire, "already_attempted_handoff_tokens", forbidden)
    monkeypatch.setattr(m, "_monitor_read_session_state_handoff", forbidden)
    monkeypatch.setattr(m, "_monitor_claim_handoff_cutover", forbidden)
    record = types.SimpleNamespace(
        worktree_id="a",
        pending_handoffs=[
            types.SimpleNamespace(**{
                "candidate": None, "successor": None, "live_cutover": True, **handoff,
            })
            for handoff in handoffs
        ],
    )

    assert m._monitor_pending_handoff_request(record) is None


def test_monitor_pending_handoff_request_returns_actionable_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)

    def read_events(**kwargs: Any) -> Any:
        event = kwargs.get("event")
        if event == "handoff_requested":
            return [
                {
                    "handoff_id": "handoff-1",
                    "session_id": "session-1",
                    "session_state": r"C:\state\handoff-request.json",
                    "storage": "file",
                    "predecessor_pid": "77",
                }
            ]
        if event == "handoff_cutover_spawn":
            return []
        return []

    monkeypatch.setattr(m.activity, "read_events", read_events)
    monkeypatch.setattr(
        m,
        "_monitor_read_session_state_handoff",
        lambda path: {
            "handoffId": "handoff-1",
            "seed": "HANDOFF_SEED",
            "worktree": "a",
            "storage": "file",
            "consumed": False,
        },
    )
    monkeypatch.setattr(m.locks, "process_start_time", lambda pid: "old-process")
    record = types.SimpleNamespace(
        worktree_id="a",
        handoffs=[
            types.SimpleNamespace(
                token="handoff-1",
                predecessor="session-1",
                candidate=None,
                successor=None,
            )
        ],
        pending_handoffs=[
            types.SimpleNamespace(
                token="handoff-1",
                predecessor="session-1",
                candidate=None,
                successor=None,
                live_cutover=True,
            )
        ],
    )

    assert m._monitor_pending_handoff_request(record) == {
        "token": "handoff-1",
        "seed": "HANDOFF_SEED",
        "worktree_id": "a",
        "predecessor_session_id": "session-1",
        "predecessor_pid": 77,
        "predecessor_start_time": "old-process",
        "session_state_path": r"C:\state\handoff-request.json",
        "storage": "file",
        "claim_path": str(tmp_path / "status-monitor-handoffs.d" / "a" / "handoff-1.json"),
    }


def test_monitor_pending_handoff_request_ignores_entry_without_live_cutover_armed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handoff recorded purely for lineage tracking (e.g. context-handoff's
    manual-mode consume backstop, or any other caller that records a handoff
    without intending an automatic spawn) must never be treated as an
    auto-spawn candidate merely because the entry exists. This is the
    replacement for PR #3041's original "existence is the gate" fix -- see
    SessionHandoff.live_cutover's own docstring."""
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)

    def read_events(**kwargs: Any) -> Any:
        event = kwargs.get("event")
        if event == "handoff_requested":
            return [
                {
                    "handoff_id": "handoff-1",
                    "session_id": "session-1",
                    "session_state": r"C:\state\handoff-request.json",
                    "storage": "file",
                }
            ]
        return []

    monkeypatch.setattr(m.activity, "read_events", read_events)

    def _fail_if_claimed(*a: Any, **k: Any) -> Any:
        raise AssertionError(
            "must never attempt a claim for a handoff not armed for live-cutover"
        )

    monkeypatch.setattr(m, "_monitor_claim_handoff_cutover", _fail_if_claimed)
    monkeypatch.setattr(
        m,
        "_monitor_read_session_state_handoff",
        lambda path: {
            "handoffId": "handoff-1",
            "seed": "HANDOFF_SEED",
            "worktree": "a",
            "storage": "file",
            "consumed": False,
        },
    )
    record = types.SimpleNamespace(
        worktree_id="a",
        handoffs=[
            types.SimpleNamespace(
                token="handoff-1",
                predecessor="session-1",
                candidate=None,
                successor=None,
                live_cutover=False,
            )
        ],
        pending_handoffs=[
            types.SimpleNamespace(
                token="handoff-1",
                predecessor="session-1",
                candidate=None,
                successor=None,
                live_cutover=False,
            )
        ],
    )

    assert m._monitor_pending_handoff_request(record) is None


def test_monitor_pending_handoff_request_skips_already_claimed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)

    def read_events(**kwargs: Any) -> Any:
        event = kwargs.get("event")
        if event == "handoff_requested":
            return [
                {
                    "handoff_id": "handoff-1",
                    "session_id": "session-1",
                    "session_state": r"C:\state\handoff-request.json",
                }
            ]
        return []

    monkeypatch.setattr(m.activity, "read_events", read_events)
    monkeypatch.setattr(m.activity, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(
        m,
        "_monitor_read_session_state_handoff",
        lambda path: {
            "handoffId": "handoff-1",
            "seed": "HANDOFF_SEED",
            "worktree": "a",
            "consumed": False,
        },
    )
    record = types.SimpleNamespace(
        worktree_id="a",
        handoffs=[
            types.SimpleNamespace(
                token="handoff-1",
                predecessor="session-1",
                candidate=None,
                successor=None,
            )
        ],
        pending_handoffs=[
            types.SimpleNamespace(
                token="handoff-1",
                predecessor="session-1",
                candidate=None,
                successor=None,
                live_cutover=True,
            )
        ],
    )

    assert m._monitor_pending_handoff_request(record) is not None
    assert m._monitor_pending_handoff_request(record) is None


def test_monitor_pending_handoff_request_tries_only_once_per_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pending handoff already spawned once -- confirmed or not -- must never
    be spawned again. Before this fix, the picker only skipped a token once a
    ``candidate``/``successor`` was actually confirmed; a spawn attempt whose
    successor never finished starting (so no candidate was ever recorded) left
    the token looking untouched on every later sweep, so a stale/expired claim
    lock (the concurrency mutex, not an outcome record) let the monitor spawn
    an unbounded pile of successor panes for the same token. Confirmed live on
    worktree b431: 20+ stacked successor panes over an hour, none ever
    reaching a confirmed candidate."""
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(m.handoff_trace, "read_trace", lambda *a, **k: [])

    def read_events(**kwargs: Any) -> Any:
        event = kwargs.get("event")
        if event == "handoff_requested":
            return [
                {
                    "handoff_id": "handoff-1",
                    "session_id": "session-1",
                    "session_state": r"C:\state\handoff-request.json",
                }
            ]
        if event == "handoff_cutover_spawn":
            # A prior attempt was already logged for this token -- it never
            # confirmed a candidate/successor, but it happened.
            return [{"handoff_token": "handoff-1"}]
        return []

    monkeypatch.setattr(m.activity, "read_events", read_events)

    def _fail_if_claimed(*a: Any, **k: Any) -> Any:
        raise AssertionError("must not re-claim a token already spawned once")

    monkeypatch.setattr(m, "_monitor_claim_handoff_cutover", _fail_if_claimed)
    monkeypatch.setattr(
        m,
        "_monitor_read_session_state_handoff",
        lambda path: {
            "handoffId": "handoff-1",
            "seed": "HANDOFF_SEED",
            "worktree": "a",
            "consumed": False,
        },
    )
    record = types.SimpleNamespace(
        worktree_id="a",
        handoffs=[
            types.SimpleNamespace(
                token="handoff-1",
                predecessor="session-1",
                candidate=None,
                successor=None,
            )
        ],
        pending_handoffs=[
            types.SimpleNamespace(
                token="handoff-1",
                predecessor="session-1",
                candidate=None,
                successor=None,
                live_cutover=True,
            )
        ],
    )

    assert m._monitor_pending_handoff_request(record) is None


def test_monitor_pending_handoff_request_counts_failed_spawn_as_attempted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A spawn that failed outright (mux/pane-create error, no pane ever
    created) only ever logs ``handoff_successor_spawn_started`` +
    ``handoff_successor_spawn_failed`` -- ``handoff_cutover_spawn`` (the
    success event) never fires. Counting only the success event would leave
    such a token with no attempted-marker at all, letting it retry unbounded
    exactly like the confirmed-candidate gap this whole gate exists to close."""
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(m.handoff_trace, "read_trace", lambda *a, **k: [])

    def read_events(**kwargs: Any) -> Any:
        event = kwargs.get("event")
        if event == "handoff_requested":
            return [
                {
                    "handoff_id": "handoff-1",
                    "session_id": "session-1",
                    "session_state": r"C:\state\handoff-request.json",
                }
            ]
        if event == "handoff_successor_spawn_started":
            return [{"handoff_token": "handoff-1"}]
        if event == "handoff_cutover_spawn":
            return []  # the spawn never succeeded -- no success event at all
        return []

    monkeypatch.setattr(m.activity, "read_events", read_events)

    def _fail_if_claimed(*a: Any, **k: Any) -> Any:
        raise AssertionError("must not re-claim a token whose spawn already failed")

    monkeypatch.setattr(m, "_monitor_claim_handoff_cutover", _fail_if_claimed)
    monkeypatch.setattr(
        m,
        "_monitor_read_session_state_handoff",
        lambda path: {
            "handoffId": "handoff-1",
            "seed": "HANDOFF_SEED",
            "worktree": "a",
            "consumed": False,
        },
    )
    record = types.SimpleNamespace(
        worktree_id="a",
        handoffs=[
            types.SimpleNamespace(
                token="handoff-1", predecessor="session-1", candidate=None, successor=None,
            )
        ],
        pending_handoffs=[
            types.SimpleNamespace(
                token="handoff-1", predecessor="session-1", candidate=None, successor=None,
                live_cutover=True,
            )
        ],
    )

    assert m._monitor_pending_handoff_request(record) is None


def _spawned_nothing_world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, attempts: Any, spawned_nothing: Any=True, trace: Any=()) -> Any:
    """``attempts`` started+failed spawn pairs for handoff-1 (each failure
    carrying ``spawned_nothing``), plus any ``trace`` duplicates; returns the
    record and the list the claim stub appends to."""
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(m.cfg, "active_project", lambda: "repo-a")
    monkeypatch.setattr(m.handoff_trace, "read_trace", lambda *a, **k: list(trace))
    started = [{"event": "handoff_successor_spawn_started", "handoff_token": "handoff-1", "ts": f"t{i}"}
               for i in range(attempts)]
    failed = [{"event": "handoff_successor_spawn_failed", "handoff_token": "handoff-1", "ts": f"t{i}",
               "spawned_nothing": spawned_nothing} for i in range(attempts)]

    def read_events(**kwargs: Any) -> Any:
        event = kwargs.get("event")
        if event == "handoff_requested":
            return [{"handoff_id": "handoff-1", "session_id": "session-1",
                     "session_state": r"C:\state\handoff-request.json"}]
        if event == "handoff_successor_spawn_started":
            return started
        if event == "handoff_successor_spawn_failed":
            return failed
        return []

    monkeypatch.setattr(m.activity, "read_events", read_events)
    claims: list[dict[Any, Any]] = []

    def claim(request: Any) -> Any:
        claims.append(request)
        return {"ok": True, "claimed": True, "path": "claim.json"}

    monkeypatch.setattr(m, "_monitor_claim_handoff_cutover", claim)
    monkeypatch.setattr(
        m, "_monitor_read_session_state_handoff",
        lambda path: {"handoffId": "handoff-1", "seed": "HANDOFF_SEED", "worktree": "a", "consumed": False},
    )
    handoff = types.SimpleNamespace(token="handoff-1", predecessor="session-1", candidate=None,
                                    successor=None, live_cutover=True)
    record = types.SimpleNamespace(worktree_id="a", handoffs=[handoff], pending_handoffs=[handoff])
    return record, claims


def test_monitor_retries_a_handoff_whose_spawn_created_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A spawn that failed before any pane or process existed (a launcher
    missing mid-update) has no successor to stack on, and the predecessor has
    already stopped: the handoff is retried rather than stranded."""
    record, claims = _spawned_nothing_world(monkeypatch, tmp_path, attempts=1)
    request = m._monitor_pending_handoff_request(record)
    assert request is not None and request["token"] == "handoff-1" and len(claims) == 1


def test_monitor_stops_retrying_a_spawn_that_created_nothing_after_the_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import sessions_pane_retire

    record, claims = _spawned_nothing_world(
        monkeypatch, tmp_path, attempts=sessions_pane_retire.MAX_PRE_SPAWN_ATTEMPTS)
    assert m._monitor_pending_handoff_request(record) is None and claims == []


def test_monitor_never_retries_a_failed_spawn_that_may_have_opened_a_pane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record, claims = _spawned_nothing_world(monkeypatch, tmp_path, attempts=1, spawned_nothing=False)
    assert m._monitor_pending_handoff_request(record) is None and claims == []


def test_monitor_counts_an_attempt_in_both_stores_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The durable trace and the rolling log hold the same events: one attempt
    recorded in both is still one attempt, so the token is still retried."""
    trace: list[Any] = [
        {"event": "handoff_successor_spawn_started", "handoff_token": "handoff-1", "ts": "t0"},
        {"event": "handoff_successor_spawn_failed", "handoff_token": "handoff-1", "ts": "t0",
         "spawned_nothing": True},
    ]
    record, claims = _spawned_nothing_world(monkeypatch, tmp_path, attempts=1, trace=trace)
    assert m._monitor_pending_handoff_request(record) is not None and len(claims) == 1


def test_monitor_pending_handoff_request_honors_durable_trace_after_log_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rolling ``activity.jsonl`` log is bounded (age + a 64-event read
    cap); a token whose spawn attempt aged out of it must still be caught via
    the durable per-project trace store, exactly like
    ``_pending_handoff_retire_requests`` already relies on for the retire
    side. Forcing every ``activity.read_events`` call to return empty here
    simulates that eviction -- only ``handoff_trace.read_trace`` carries the
    prior attempt."""
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(m.cfg, "active_project", lambda: "repo-a")
    monkeypatch.setattr(
        m.handoff_trace,
        "read_trace",
        lambda project, worktree_id: [{
            "event": "handoff_successor_spawn_started",
            "handoff_token": "handoff-1",
        }],
    )

    def read_events(**kwargs: Any) -> Any:
        event = kwargs.get("event")
        if event == "handoff_requested":
            return [
                {
                    "handoff_id": "handoff-1",
                    "session_id": "session-1",
                    "session_state": r"C:\state\handoff-request.json",
                }
            ]
        return []  # the rolling log has evicted every spawn-attempt event

    monkeypatch.setattr(m.activity, "read_events", read_events)

    def _fail_if_claimed(*a: Any, **k: Any) -> Any:
        raise AssertionError(
            "must not re-claim a token whose only attempted-record is the "
            "durable trace store"
        )

    monkeypatch.setattr(m, "_monitor_claim_handoff_cutover", _fail_if_claimed)
    monkeypatch.setattr(
        m,
        "_monitor_read_session_state_handoff",
        lambda path: {
            "handoffId": "handoff-1",
            "seed": "HANDOFF_SEED",
            "worktree": "a",
            "consumed": False,
        },
    )
    record = types.SimpleNamespace(
        worktree_id="a",
        handoffs=[
            types.SimpleNamespace(
                token="handoff-1", predecessor="session-1", candidate=None, successor=None,
            )
        ],
        pending_handoffs=[
            types.SimpleNamespace(
                token="handoff-1", predecessor="session-1", candidate=None, successor=None,
                live_cutover=True,
            )
        ],
    )

    assert m._monitor_pending_handoff_request(record) is None


def test_monitor_claim_handoff_cutover_acquires_fresh_claim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    logged: list[Any] = []
    monkeypatch.setattr(m.activity, "log_event", lambda *a, **k: logged.append((a, k)))
    monkeypatch.setattr(m.locks, "process_start_time", lambda pid: "live-start")

    request: dict[Any, Any] = {
        "token": "handoff-1",
        "worktree_id": "a",
        "predecessor_session_id": "session-1",
    }
    claim = m._monitor_claim_handoff_cutover(request)
    claim_path = tmp_path / "status-monitor-handoffs.d" / "a" / "handoff-1.json"

    assert claim == {
        "ok": True,
        "claimed": True,
        "path": str(claim_path),
    }
    assert claim_path.exists()
    payload = json.loads(claim_path.read_text(encoding="utf-8"))
    assert payload["pid"] == m.os.getpid()
    assert payload["start_time"] == "live-start"
    assert logged[0][1]["outcome"] == "acquired"


def test_monitor_claim_handoff_cutover_keeps_live_claim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    logged: list[Any] = []
    monkeypatch.setattr(m.activity, "log_event", lambda *a, **k: logged.append((a, k)))
    monkeypatch.setattr(m.locks, "process_start_time", lambda pid: "live-start")

    request: dict[Any, Any] = {
        "token": "handoff-1",
        "worktree_id": "a",
        "predecessor_session_id": "session-1",
    }
    first = m._monitor_claim_handoff_cutover(request)
    second = m._monitor_claim_handoff_cutover(request)

    assert first == {
        "ok": True,
        "claimed": True,
        "path": str(tmp_path / "status-monitor-handoffs.d" / "a" / "handoff-1.json"),
    }
    assert second == {
        "ok": True,
        "claimed": False,
        "path": str(tmp_path / "status-monitor-handoffs.d" / "a" / "handoff-1.json"),
    }
    assert (tmp_path / "status-monitor-handoffs.d" / "a" / "handoff-1.json").exists()
    assert logged[0][1]["outcome"] == "acquired"
    assert logged[1][1]["outcome"] == "already-claimed"


def test_monitor_claim_handoff_cutover_reclaims_dead_pid_claim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    logged: list[Any] = []
    monkeypatch.setattr(m.activity, "log_event", lambda *a, **k: logged.append((a, k)))
    monkeypatch.setattr(
        m.locks,
        "pid_alive",
        lambda pid: False if pid == 777 else True,
    )
    monkeypatch.setattr(
        m.locks,
        "process_start_time",
        lambda pid: "new-start" if pid == m.os.getpid() else "old-start",
    )
    claim_path = tmp_path / "status-monitor-handoffs.d" / "a" / "handoff-1.json"
    claim_path.parent.mkdir(parents=True, exist_ok=True)
    claim_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "kind": "handoff-cutover-claim",
                "token": "handoff-1",
                "worktree_id": "a",
                "session_id": "session-1",
                "pid": 777,
                "start_time": "old-start",
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        ),
        encoding="utf-8",
    )

    claim = m._monitor_claim_handoff_cutover(
        {
            "token": "handoff-1",
            "worktree_id": "a",
            "predecessor_session_id": "session-1",
        }
    )

    assert claim == {"ok": True, "claimed": True, "path": str(claim_path)}
    payload = json.loads(claim_path.read_text(encoding="utf-8"))
    assert payload["pid"] == m.os.getpid()
    assert payload["start_time"] == "new-start"
    assert logged[-1][1]["outcome"] == "acquired"
    assert logged[-1][1]["claim_reclaimed"] is True
    assert logged[-1][1]["stale_reason"] == "pid-gone"
    assert logged[-1][1]["prior_pid"] == 777


def test_monitor_claim_handoff_cutover_reclaims_expired_live_pid_claim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    monkeypatch.setenv("AGENT_WORKTREES_STATUS_MONITOR_HANDOFF_CLAIM_STALE_SECONDS", "60")
    logged: list[Any] = []
    monkeypatch.setattr(m.activity, "log_event", lambda *a, **k: logged.append((a, k)))
    monkeypatch.setattr(m.locks, "pid_alive", lambda pid: True)
    monkeypatch.setattr(
        m.locks,
        "process_start_time",
        lambda pid: "same-start" if pid != m.os.getpid() else "new-start",
    )
    claim_path = tmp_path / "status-monitor-handoffs.d" / "a" / "handoff-1.json"
    claim_path.parent.mkdir(parents=True, exist_ok=True)
    claim_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "kind": "handoff-cutover-claim",
                "token": "handoff-1",
                "worktree_id": "a",
                "session_id": "session-1",
                "pid": 777,
                "start_time": "same-start",
                "created_at": (
                    datetime.now(timezone.utc) - timedelta(minutes=10)
                ).isoformat(timespec="seconds"),
            }
        ),
        encoding="utf-8",
    )

    claim = m._monitor_claim_handoff_cutover(
        {
            "token": "handoff-1",
            "worktree_id": "a",
            "predecessor_session_id": "session-1",
        }
    )

    assert claim == {"ok": True, "claimed": True, "path": str(claim_path)}
    assert logged[-1][1]["claim_reclaimed"] is True
    assert logged[-1][1]["stale_reason"] == "age-expired"
    assert logged[-1][1]["stale_age_seconds"] >= 600


def test_reclaim_does_not_overwrite_a_newer_live_claim_when_restoring(tmp_path: Path) -> None:
    """If the displaced content doesn't match what the staleness check
    actually inspected (a third contender republished a genuinely live claim
    at `path` in the interim), restoring must never clobber that live claim
    -- even when something *else* has since occupied `path` a second time
    before the restore itself runs."""
    path = tmp_path / "handoff-1.json"
    stale_claim: dict[Any, Any] = {"pid": 777, "token": "handoff-1"}
    path.write_text(json.dumps(stale_claim), encoding="utf-8")

    real_replace = os.replace
    newer_claim: dict[Any, Any] = {"pid": 999, "token": "handoff-1", "created_at": "now"}

    def replace_then_reoccupy(src: Any, dst: Any) -> Any:
        real_replace(src, dst)
        # Simulate a third contender publishing a brand-new live claim at
        # `path` in the exact window between our os.replace and our
        # mismatch-driven restore attempt.
        path.write_text(json.dumps(newer_claim), encoding="utf-8")

    with patch("agent_worktrees.status_monitor_runtime.os.replace", side_effect=replace_then_reoccupy):
        ok, reclaimed, error = m._monitor_reclaim_stale_handoff_cutover_claim(
            path, {"pid": 111, "token": "handoff-1"},
            expected_stale_claim={"pid": 42, "token": "handoff-1"},  # deliberate mismatch
        )

    assert (ok, reclaimed, error) == (True, False, None)
    # The third contender's live claim must survive untouched.
    assert json.loads(path.read_text(encoding="utf-8")) == newer_claim


def test_reclaim_fails_closed_when_unreadable_claim_was_actually_live(tmp_path: Path) -> None:
    """A staleness check that found an unreadable/torn file (claim=None,
    reason=age-expired via file mtime) must not let a reclaimer treat a
    *now-readable, valid* claim at the same path as a match -- someone else
    published a genuinely live claim there, not the torn file originally
    assessed."""
    path = tmp_path / "handoff-1.json"
    live_claim: dict[Any, Any] = {"pid": 999, "token": "handoff-1"}
    path.write_text(json.dumps(live_claim), encoding="utf-8")

    ok, reclaimed, error = m._monitor_reclaim_stale_handoff_cutover_claim(
        path, {"pid": 111, "token": "handoff-1"},
        expected_stale_claim=None,  # the staleness check found no parseable claim
    )

    assert (ok, reclaimed, error) == (True, False, None)
    assert json.loads(path.read_text(encoding="utf-8")) == live_claim


def test_reclaim_proceeds_when_displaced_content_matches_expected(tmp_path: Path) -> None:
    """The ordinary, non-racing path: the displaced content matches exactly
    what the staleness check inspected -- reclaim proceeds and publishes."""
    path = tmp_path / "handoff-1.json"
    stale_claim: dict[Any, Any] = {"pid": 777, "token": "handoff-1"}
    path.write_text(json.dumps(stale_claim), encoding="utf-8")

    ok, reclaimed, error = m._monitor_reclaim_stale_handoff_cutover_claim(
        path, {"pid": 111, "token": "handoff-1"},
        expected_stale_claim=stale_claim,
    )

    assert (ok, reclaimed, error) == (True, True, None)
    assert json.loads(path.read_text(encoding="utf-8")) == {"pid": 111, "token": "handoff-1"}


def test_monitor_claim_handoff_cutover_stale_reclaim_is_single_winner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    monkeypatch.setenv("AGENT_WORKTREES_STATUS_MONITOR_HANDOFF_CLAIM_STALE_SECONDS", "1")
    monkeypatch.setattr(m.activity, "log_event", lambda *a, **k: None)
    # Only the pre-seeded dead claim's pid (777) is "gone" -- the current
    # process's own pid must read alive, exactly like reality (a process is
    # never dead to itself). Mocking pid_alive to unconditionally return
    # False for *every* pid -- including the reclaiming thread's own live
    # pid -- was the actual root cause of this test's flakiness: it let a
    # slower thread's staleness check see the faster thread's already-
    # published, genuinely-live winning claim as "stale" too (pid-gone),
    # triggering a second, cascading reclaim that could steal the win.
    monkeypatch.setattr(m.locks, "pid_alive", lambda pid: pid != 777)
    monkeypatch.setattr(m.locks, "process_start_time", lambda pid: f"start-{pid}")
    claim_path = tmp_path / "status-monitor-handoffs.d" / "a" / "handoff-1.json"
    claim_path.parent.mkdir(parents=True, exist_ok=True)
    claim_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "kind": "handoff-cutover-claim",
                "token": "handoff-1",
                "worktree_id": "a",
                "session_id": "session-1",
                "pid": 777,
                "start_time": "dead-start",
                "created_at": (
                    datetime.now(timezone.utc) - timedelta(minutes=10)
                ).isoformat(timespec="seconds"),
            }
        ),
        encoding="utf-8",
    )
    barrier = threading.Barrier(2)
    original = m._monitor_handoff_claim_staleness

    def synchronized_staleness(path: Any, claim: Any=None) -> Any:
        info = original(path, claim)
        if info.get("stale"):
            barrier.wait(timeout=5)
        return info

    monkeypatch.setattr(m, "_monitor_handoff_claim_staleness", synchronized_staleness)
    request: dict[Any, Any] = {
        "token": "handoff-1",
        "worktree_id": "a",
        "predecessor_session_id": "session-1",
    }
    results: list[Any] = []

    def worker() -> Any:
        results.append(m._monitor_claim_handoff_cutover(request))

    first = threading.Thread(target=worker)
    second = threading.Thread(target=worker)
    first.start()
    second.start()
    first.join(timeout=5)
    second.join(timeout=5)

    assert len(results) == 2
    assert sorted(result["claimed"] for result in results) == [False, True]
    payload = json.loads(claim_path.read_text(encoding="utf-8"))
    assert payload["pid"] == m.os.getpid()


def test_sweep_does_not_retry_after_verification_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    _wire_monitor_handoff_session(tmp_path, monkeypatch)

    def read_events(**kwargs: Any) -> Any:
        event = kwargs.get("event")
        if event == "handoff_requested":
            return [
                {
                    "handoff_id": "handoff-1",
                    "session_id": "session-1",
                    "session_state": r"C:\state\handoff-request.json",
                }
            ]
        return []

    monkeypatch.setattr(m.activity, "read_events", read_events)
    monkeypatch.setattr(m.activity, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(
        m,
        "_monitor_read_session_state_handoff",
        lambda path: {
            "handoffId": "handoff-1",
            "seed": "HANDOFF_SEED",
            "worktree": "a",
            "consumed": False,
        },
    )
    triggered: list[Any] = []

    def trigger(item: Any) -> Any:
        assert m.Path(item["claim_path"]).exists()
        triggered.append(item)
        return 4, {"ok": False, "candidate_status": "session-association-timeout"}

    monkeypatch.setattr(
        m,
        "_monitor_trigger_handoff_cutover",
        trigger,
    )

    assert m._monitor_sweep("tmux", "T", "P", set()) == 1
    assert m._monitor_sweep("tmux", "T", "P", set()) == 1
    assert len(triggered) == 1


def test_monitor_pending_handoff_predecessor_retire_uses_logged_predecessor_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    monkeypatch.setattr(m.handoff_trace, "read_trace", lambda *a, **k: [])

    def read_events(**kwargs: Any) -> Any:
        event = kwargs.get("event")
        if event == "handoff_cutover_spawn":
            return [{
                "handoff_token": "handoff-1",
                "session_id": "session-1",
                "old_pane": "%9",
                "expected_mux_session": "wt-a",
                "predecessor_copilot_pid": 77,
                "predecessor_copilot_start_time": "old-process",
            }]
        if event == "handoff_predecessor_retire":
            return []
        return []

    monkeypatch.setattr(m.activity, "read_events", read_events)
    record = types.SimpleNamespace(
        worktree_id="a",
        handoffs=[
            types.SimpleNamespace(
                token="handoff-1",
                predecessor="session-1",
                candidate="successor-1",
                successor=None,
            )
        ],
        pending_handoffs=[
            types.SimpleNamespace(
                token="handoff-1",
                predecessor="session-1",
                candidate="successor-1",
                successor=None,
            )
        ],
    )

    assert m._monitor_pending_handoff_predecessor_retire(record) == {
        "handoff_token": "handoff-1",
        "worktree_id": "a",
        "predecessor_session_id": "session-1",
        "predecessor_pid": 77,
        "predecessor_start_time": "old-process",
        "retire_pane": "%9",
        "mux_session": "wt-a",
        "successor_session_id": "successor-1",
        "retire_reason": "monitor-successor-candidate",
    }


def test_monitor_pending_handoff_predecessor_retire_retries_after_failed_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retire attempt that failed (e.g. "left-running" on an identity
    mismatch) must stay retryable -- only a genuinely successful retirement
    ("gone") counts as handled. Before this fix, ANY logged
    ``handoff_predecessor_retire`` event -- success or failure -- permanently
    suppressed every future attempt, silently stranding the pane forever."""
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    monkeypatch.setattr(m.handoff_trace, "read_trace", lambda *a, **k: [])

    def read_events(**kwargs: Any) -> Any:
        event = kwargs.get("event")
        if event == "handoff_cutover_spawn":
            return [{
                "handoff_token": "handoff-1",
                "session_id": "session-1",
                "old_pane": "%9",
                "expected_mux_session": "wt-a",
                "predecessor_copilot_pid": 77,
                "predecessor_copilot_start_time": "old-process",
            }]
        if event == "handoff_predecessor_retire":
            return [{
                "handoff_token": "handoff-1",
                "outcome": "left-running",
                "method": "process-identity-mismatch",
            }]
        return []

    monkeypatch.setattr(m.activity, "read_events", read_events)
    record = types.SimpleNamespace(
        worktree_id="a",
        handoffs=[
            types.SimpleNamespace(
                token="handoff-1",
                predecessor="session-1",
                candidate="successor-1",
                successor=None,
            )
        ],
        pending_handoffs=[
            types.SimpleNamespace(
                token="handoff-1",
                predecessor="session-1",
                candidate="successor-1",
                successor=None,
            )
        ],
    )

    assert m._monitor_pending_handoff_predecessor_retire(record) is not None


def test_monitor_pending_handoff_predecessor_retire_skips_after_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    monkeypatch.setattr(m.handoff_trace, "read_trace", lambda *a, **k: [])

    def read_events(**kwargs: Any) -> Any:
        event = kwargs.get("event")
        if event == "handoff_cutover_spawn":
            return [{
                "handoff_token": "handoff-1",
                "session_id": "session-1",
                "old_pane": "%9",
                "expected_mux_session": "wt-a",
                "predecessor_copilot_pid": 77,
                "predecessor_copilot_start_time": "old-process",
            }]
        if event == "handoff_predecessor_retire":
            return [{"handoff_token": "handoff-1", "outcome": "gone", "method": "graceful"}]
        return []

    monkeypatch.setattr(m.activity, "read_events", read_events)
    record = types.SimpleNamespace(
        worktree_id="a",
        handoffs=[
            types.SimpleNamespace(
                token="handoff-1",
                predecessor="session-1",
                candidate="successor-1",
                successor=None,
            )
        ],
        pending_handoffs=[
            types.SimpleNamespace(
                token="handoff-1",
                predecessor="session-1",
                candidate="successor-1",
                successor=None,
            )
        ],
    )

    assert m._monitor_pending_handoff_predecessor_retire(record) is None


def test_monitor_trigger_handoff_cutover_retires_confirmed_successor(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_binding_call: dict[Any, Any] = {}

    def binding(sid: Any, *, expected_session_name: Any=None) -> Any:
        captured_binding_call["sid"] = sid
        captured_binding_call["expected_session_name"] = expected_session_name
        return {
            "pane_id": "%9",
            "copilot_pid": 77,
            "copilot_start_time": "old-process",
            "session_name": "wt-a",
        }

    monkeypatch.setattr(m.sessions, "mux_binding_for_session", binding)
    monkeypatch.setattr(m.sessions, "mux_session_name", lambda wt_id: f"wt-{wt_id}")
    captured: dict[Any, Any] = {}

    def spawn(args: Any) -> Any:
        captured["spawn"] = args
        return 0, {
            "ok": True,
            "session": "wt-a",
            "old_pane": "%9",
            "new_pane": "%10",
            "candidate_session": "successor-1",
        }

    def retire(request: Any) -> Any:
        captured["retire"] = request
        return 0, {"ok": True}

    monkeypatch.setattr(m, "_handoff_cutover_spawn_result", spawn)
    monkeypatch.setattr(m, "_monitor_retire_handoff_predecessor", retire)

    rc, response = m._monitor_trigger_handoff_cutover(
        {
            "token": "handoff-1",
            "seed": "HANDOFF_SEED",
            "worktree_id": "a",
            "predecessor_session_id": "session-1",
            "predecessor_pid": 77,
            "predecessor_start_time": "old-process",
        }
    )

    assert rc == 0
    assert response["candidate_session"] == "successor-1"
    # The binding lookup is scoped to THIS worktree's mux session (never a
    # bare, unscoped session_id.startswith("wt-") match across every worktree).
    assert captured_binding_call == {"sid": "session-1", "expected_session_name": "wt-a"}
    assert captured["spawn"].old_pane == "%9"
    assert captured["spawn"].expected_copilot_pid == 77
    assert captured["spawn"].expected_copilot_start_time == "old-process"
    assert captured["retire"] == {
        "handoff_token": "handoff-1",
        "worktree_id": "a",
        "predecessor_session_id": "session-1",
        "predecessor_pid": 77,
        "predecessor_start_time": "old-process",
        "retire_pane": "%9",
        "mux_session": "wt-a",
        "successor_session_id": "successor-1",
        "retire_reason": "monitor-successor-candidate",
    }


def test_monitor_trigger_handoff_cutover_trusts_fresh_binding_over_bad_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression (#handoff-cutover-lifecycle-journal): a caller-supplied
    ``predecessor_pid`` hint (historically context-handoff's own Node
    extension-host pid, never the actual `copilot` process) must NOT gate
    acceptance of a freshly resolved, session-scoped mux binding -- requiring
    agreement with that hint is exactly what silently and permanently
    stranded every predecessor pane past the first handoff on a worktree
    (the wrong pid got recorded into ``handoff_cutover_spawn`` and later
    failed the retire step's identity check forever)."""
    monkeypatch.setattr(
        m.sessions,
        "mux_binding_for_session",
        lambda sid, **kw: {
            "pane_id": "%9",
            "copilot_pid": 12345,  # the REAL copilot pid
            "copilot_start_time": "real-start",
            "session_name": "wt-a",
        },
    )
    monkeypatch.setattr(m.sessions, "mux_session_name", lambda wt_id: f"wt-{wt_id}")
    captured: dict[Any, Any] = {}
    monkeypatch.setattr(
        m,
        "_handoff_cutover_spawn_result",
        lambda args: (cast(Callable[..., Any], captured.__setitem__)("spawn", args), (0, {"ok": True}))[1],
    )

    m._monitor_trigger_handoff_cutover(
        {
            "token": "handoff-1",
            "seed": "HANDOFF_SEED",
            "worktree_id": "a",
            "predecessor_session_id": "session-1",
            # A wrong hint (e.g. an MCP-extension host pid), deliberately
            # disagreeing with the binding above.
            "predecessor_pid": 999999,
            "predecessor_start_time": "wrong-start",
        }
    )

    assert captured["spawn"].old_pane == "%9"
    assert captured["spawn"].expected_copilot_pid == 12345
    assert captured["spawn"].expected_copilot_start_time == "real-start"


def test_monitor_retire_handoff_predecessor_preserves_identity_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda raw: raw)
    monkeypatch.setattr(m.sessions, "mux_session_for_pane", lambda pane: "wt-a")
    monkeypatch.setattr(
        m.sessions,
        "mux_binding_for_session",
        lambda sid: {
            "pane_id": "%9",
            "copilot_pid": 77,
            "copilot_start_time": "new-process",
        },
    )
    monkeypatch.setattr(
        m.sessions,
        "mux_retire_pane",
        lambda *a, **k: pytest.fail("must not retire an unverified process"),
    )
    monkeypatch.setattr(m.activity, "log_event", lambda *a, **k: None)

    rc, result = m._monitor_retire_handoff_predecessor(
        {
            "handoff_token": "handoff-1",
            "worktree_id": "a",
            "predecessor_session_id": "session-1",
            "predecessor_pid": 77,
            "predecessor_start_time": "old-process",
            "retire_pane": "%9",
            "mux_session": "wt-a",
            "successor_session_id": "successor-1",
            "retire_reason": "monitor-successor-linked",
        }
    )

    assert rc == 1
    assert result["method"] == "process-identity-mismatch"


def test_sweep_triggers_pending_handoff_cutover_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    _wire_monitor_handoff_session(tmp_path, monkeypatch)
    request: dict[Any, Any] = {
        "token": "handoff-1",
        "seed": "HANDOFF_SEED",
        "worktree_id": "a",
        "predecessor_session_id": "session-1",
        "session_state_path": r"C:\state\handoff-request.json",
        "storage": "file",
    }
    triggered: list[Any] = []

    monkeypatch.setattr(m, "_monitor_pending_handoff_request", lambda record: request)
    monkeypatch.setattr(
        m,
        "_monitor_trigger_handoff_cutover",
        lambda item: triggered.append(item),
    )

    assert m._monitor_sweep("tmux", "T", "P", set()) == 1
    assert triggered == [request]


def test_sweep_triggers_pending_handoff_cutover_for_dormant_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    monkeypatch.setattr(m, "_warm_list_cache_for_active_project", lambda **kw: 0)
    monkeypatch.setattr(m.cfg, "project_name", lambda: "repo-a")
    monkeypatch.setattr(m.cfg, "tracking_dir", lambda: m.Path("/tracking"))
    monkeypatch.setattr(
        m, "_activate_project_for_path", lambda *a, **k: m.cfg.set_active_project("repo-a")
    )
    monkeypatch.setattr(
        m,
        "_find_record_for_path",
        lambda path: types.SimpleNamespace(
            worktree_id="a",
            worktree_path=path,
            handoffs=[],
            pending_handoffs=[],
        ),
    )
    dormant = types.SimpleNamespace(
        worktree_id="dormant",
        worktree_path="/w/dormant",
        handoffs=[
            types.SimpleNamespace(
                token="handoff-1",
                predecessor="session-1",
                candidate=None,
                successor=None,
                state="pending",
            )
        ],
        pending_handoffs=[
            types.SimpleNamespace(
                token="handoff-1",
                predecessor="session-1",
                candidate=None,
                successor=None,
                state="pending",
            )
        ],
    )
    monkeypatch.setattr(m.tracking, "list_records", lambda path: [dormant])
    _capture_set(monkeypatch)
    triggered: list[Any] = []
    mux_checked: list[Any] = []

    def pending(record: Any) -> Any:
        if getattr(record, "worktree_id", None) == "dormant":
            return {
                "token": "handoff-1",
                "seed": "HANDOFF_SEED",
                "worktree_id": "dormant",
                "predecessor_session_id": "session-1",
            }
        return None

    monkeypatch.setattr(m, "_monitor_pending_handoff_request", pending)
    monkeypatch.setattr(
        m,
        "_monitor_pending_handoff_predecessor_retire",
        lambda record, **kwargs: None,
    )
    monkeypatch.setattr(
        m,
        "_monitor_trigger_handoff_cutover",
        lambda item: triggered.append(item),
    )

    def has_mux_session(worktree_id: Any) -> Any:
        # A dormant worktree missed by this tick's served-pane pass can still
        # have a genuinely live mux session -- that is what this test is
        # exercising -- so report it as live.
        mux_checked.append(worktree_id)
        return worktree_id == "dormant"

    monkeypatch.setattr(m.sessions, "has_mux_session", has_mux_session)

    prior = m.cfg.active_project()
    try:
        assert m._monitor_sweep("tmux", "T", "P", set()) == 1
    finally:
        m.cfg.set_active_project(prior)
    assert triggered == [{
        "token": "handoff-1",
        "seed": "HANDOFF_SEED",
        "worktree_id": "dormant",
        "predecessor_session_id": "session-1",
    }]
    assert "dormant" in mux_checked


def test_sweep_skips_pending_handoff_cutover_when_not_actually_in_mux(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pending handoff on a worktree with no live mux session must never
    trigger live cutover choreography, even though its ledger still carries
    pending-handoff state (#handoff-cutover-head-misalignment follow-up)."""
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {})
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    monkeypatch.setattr(m, "_warm_list_cache_for_active_project", lambda **kw: 0)
    monkeypatch.setattr(m.cfg, "project_name", lambda: "repo-a")
    monkeypatch.setattr(m.cfg, "tracking_dir", lambda: m.Path("/tracking"))
    monkeypatch.setattr(
        m, "_activate_project_for_path", lambda *a, **k: m.cfg.set_active_project("repo-a")
    )
    truly_dormant = types.SimpleNamespace(
        worktree_id="not-in-mux",
        worktree_path="/w/not-in-mux",
        handoffs=[
            types.SimpleNamespace(
                token="handoff-2",
                predecessor="session-2",
                candidate=None,
                successor=None,
                state="pending",
            )
        ],
        pending_handoffs=[
            types.SimpleNamespace(
                token="handoff-2",
                predecessor="session-2",
                candidate=None,
                successor=None,
                state="pending",
            )
        ],
    )
    monkeypatch.setattr(m.tracking, "list_records", lambda path: [truly_dormant])
    _capture_set(monkeypatch)
    triggered: list[Any] = []

    monkeypatch.setattr(
        m,
        "_monitor_pending_handoff_request",
        lambda record: {
            "token": "handoff-2",
            "seed": "HANDOFF_SEED",
            "worktree_id": "not-in-mux",
            "predecessor_session_id": "session-2",
        },
    )
    monkeypatch.setattr(
        m,
        "_monitor_pending_handoff_predecessor_retire",
        lambda record, **kwargs: None,
    )
    monkeypatch.setattr(
        m,
        "_monitor_trigger_handoff_cutover",
        lambda item: triggered.append(item),
    )
    # No live mux session exists anywhere for this worktree.
    monkeypatch.setattr(m.sessions, "has_mux_session", lambda worktree_id: False)

    prior = m.cfg.active_project()
    try:
        assert m._monitor_sweep("tmux", "T", "P", set()) == 0
    finally:
        m.cfg.set_active_project(prior)
    assert triggered == []


def test_sweep_never_scans_dormant_handoffs_without_a_mux_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a mux binary at all, the dormant-worktree scan must not run --
    mirroring the served-pane pass's own ``if mux_bin:`` gate."""
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {})
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    monkeypatch.setattr(m, "_warm_list_cache_for_active_project", lambda **kw: 0)
    monkeypatch.setattr(m.cfg, "project_name", lambda: "repo-a")
    monkeypatch.setattr(m.cfg, "tracking_dir", lambda: m.Path("/tracking"))
    monkeypatch.setattr(
        m, "_activate_project_for_path", lambda *a, **k: m.cfg.set_active_project("repo-a")
    )

    def list_records_should_not_be_called(path: Any) -> Any:
        raise AssertionError("dormant-worktree scan must not run without a mux binary")

    monkeypatch.setattr(m.tracking, "list_records", list_records_should_not_be_called)
    _capture_set(monkeypatch)

    prior = m.cfg.active_project()
    try:
        assert m._monitor_sweep(None, "T", "P", set()) == 0
    finally:
        m.cfg.set_active_project(prior)


def test_sweep_does_not_double_trigger_same_pending_handoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    _wire_monitor_handoff_session(tmp_path, monkeypatch)
    request: dict[Any, Any] = {"token": "handoff-1"}
    triggered: list[Any] = []
    seen: dict[Any, Any] = {"done": False}

    def pending(record: Any) -> Any:
        if seen["done"]:
            return None
        return request

    monkeypatch.setattr(m, "_monitor_pending_handoff_request", pending)
    monkeypatch.setattr(
        m,
        "_monitor_trigger_handoff_cutover",
        lambda item: cast(Callable[..., Any], triggered.append)(item) or cast(Callable[..., Any], seen.__setitem__)("done", True),
    )

    assert m._monitor_sweep("tmux", "T", "P", set()) == 1
    assert m._monitor_sweep("tmux", "T", "P", set()) == 1
    assert triggered == [request]


def test_sweep_leaves_sessions_without_pending_handoff_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    monkeypatch.setattr(m, "_warm_list_cache_for_active_project", lambda **kw: 0)
    monkeypatch.setattr(
        m,
        "_find_record_for_path",
        lambda path: types.SimpleNamespace(
            worktree_id="a",
            handoffs=[],
            pending_handoffs=[],
        ),
    )
    _capture_set(monkeypatch)
    spawned: list[Any] = []
    monkeypatch.setattr(
        m,
        "_monitor_pending_handoff_request",
        lambda record: None,
    )
    monkeypatch.setattr(
        m,
        "_monitor_trigger_handoff_cutover",
        lambda item: spawned.append(item),
    )

    assert m._monitor_sweep("tmux", "T", "P", set()) == 1
    assert spawned == []


def test_sweep_monitor_opt_out_skips_proactive_handoff_cutover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_WORKTREES_STATUS_MONITOR", "0")
    _wire_monitor_handoff_session(tmp_path, monkeypatch)
    monkeypatch.setattr(
        m,
        "_monitor_pending_handoff_request",
        lambda record: None,
    )
    _capture_set(monkeypatch)
    spawned: list[Any] = []
    monkeypatch.setattr(
        m,
        "_monitor_trigger_handoff_cutover",
        lambda item: spawned.append(item),
    )

    assert m._monitor_sweep("tmux", "T", "P", set()) == 1
    assert spawned == []


def test_ensure_monitor_noop_when_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A live, current-runtime monitor lock suppresses a duplicate spawn."""
    from agent_worktrees import locks

    lock = tmp_path / "status-monitor.lock"
    monkeypatch.setattr(m, "_monitor_lock_path", lambda: lock)
    spawned: list[list[str]] = []
    monkeypatch.setattr(m, "_spawn_detached", lambda argv: spawned.append(argv))

    # This test process is a live pid; its sys.prefix is not under a versions/
    # slot, so _runtime_superseded() is False -> treated as a live current owner.
    locks.write_lock(lock, extra={"prefix": m.os.path.realpath(m.sys.prefix)})
    m._ensure_status_monitor()
    assert spawned == []  # no duplicate

    locks.remove_lock(lock)
    m._ensure_status_monitor()
    assert len(spawned) == 1  # spawned when absent


def test_ensure_replaces_muxless_owner_when_mux_is_available(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import locks
    import shutil

    lock = tmp_path / "status-monitor.lock"
    monkeypatch.setattr(m, "_monitor_lock_path", lambda: lock)
    locks.write_lock(
        lock,
        extra={"prefix": m.os.path.realpath(m.sys.prefix), "mux": False},
    )
    monkeypatch.setattr(shutil, "which", lambda name: "psmux" if name == "psmux" else None)
    spawned: list[list[str]] = []
    monkeypatch.setattr(m, "_spawn_detached", lambda argv: cast(Callable[..., Any], spawned.append)(argv) or True)

    assert m._ensure_status_monitor() is True
    assert len(spawned) == 1


def test_status_updater_delegates_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the monitor opted in, the per-session updater registers + ensures the
    monitor and returns without running its own loop."""
    monkeypatch.setenv("AGENT_WORKTREES_STATUS_MONITOR", "1")
    registered: list[tuple[str, str]] = []
    ensured: list[bool] = []
    monkeypatch.setattr(
        m,
        "_register_session_for_monitor",
        lambda sess, path: cast(Callable[..., Any], registered.append)((sess, path)) or True,
    )
    monkeypatch.setattr(m, "_ensure_status_monitor", lambda: cast(Callable[..., Any], ensured.append)(True) or True)
    # If it fell through to the real loop it would call _render_status_segment;
    # make that explode so a regression is loud.
    monkeypatch.setattr(m, "_render_status_segment", _boom)

    rc = m.cmd_status_updater(
        argparse.Namespace(session="wt-a", mux="tmux", path="/w/a", interval=5)
    )
    assert rc == 0
    assert registered == [("wt-a", "/w/a")]
    assert ensured == [True]


def test_status_updater_falls_back_when_monitor_cannot_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """If the monitor can't be ensured, the per-session updater must still run --
    a session is never left without a status bar (a-la-carte inline fallback)."""
    monkeypatch.setenv("AGENT_WORKTREES_STATUS_MONITOR", "1")
    monkeypatch.setattr(m, "_register_session_for_monitor", lambda s, p: True)
    monkeypatch.setattr(m, "_ensure_status_monitor", lambda: False)  # spawn failed
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    # Prove we REACHED the per-session loop (did not early-return via the monitor
    # path) by short-circuiting it at its first self-retire check.
    reached: list[Any] = []
    monkeypatch.setattr(
        m, "_runtime_superseded", lambda *a, **k: bool(cast(Callable[..., Any], reached.append)(True)) or True
    )

    rc = m.cmd_status_updater(
        argparse.Namespace(session="wt-a", mux="tmux", path="/w/a", interval=5)
    )
    assert rc == 0
    assert reached  # fell through into the per-session loop


def test_activate_force_clears_prior_project_on_unresolved(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under force, an unresolved path must NOT leave a prior session's project
    active (else the monitor renders one session with another's context)."""
    from agent_worktrees import config as cfg

    monkeypatch.setattr(m, "_git_toplevel", lambda p: None)  # unresolved
    try:
        cfg.set_active_project("prev")
        m._activate_project_for_path("/no/repo", force=True)
        assert cfg.active_project() is None  # cleared under force
        # without force, an already-active project is left untouched
        cfg.set_active_project("prev")
        m._activate_project_for_path("/no/repo", force=False)
        assert cfg.active_project() == "prev"
    finally:
        cfg.set_active_project(None)


def _boom(*a: Any, **k: Any) -> Any:  # pragma: no cover - only fires on regression
    raise AssertionError("per-session loop ran despite monitor being enabled")


# ---------------------------------------------------------------------------
# _ensure_status_monitor -- version-skew regression: a long-delayed caller
# (e.g. status-monitor-reap-stale, which can run up to its configured delay
# after being spawned) must spawn with the CURRENT runtime slot's
# interpreter, not its own process's possibly-stale sys.executable.
# ---------------------------------------------------------------------------


def _write_valid_slot(tmp_path: Path, version: str = "1.0.0-dev1", *, sub: Any=("Scripts", "python.exe")) -> Any:
    """Create a realistic ``versions/<version>/<sub>`` interpreter plus its
    matching ``.install-complete.json`` completion marker, so
    ``current_runtime_python()``'s marker validation succeeds. Emits the
    REAL canonical schema (``version``/``completed_at``/``pid``), matching
    ``scripts/versioned_runtime.py``'s own ``validate_marker()`` -- not
    just a bare ``{"version": ...}``, which the stricter schema check
    would otherwise reject."""
    import json
    slot = tmp_path / "versions" / version
    python_path = slot.joinpath(*sub)
    python_path.parent.mkdir(parents=True)
    python_path.write_text("", encoding="utf-8")
    (slot / ".install-complete.json").write_text(
        json.dumps({"version": version, "completed_at": "2026-01-01T00:00:00Z", "pid": 1}),
        encoding="utf-8",
    )
    return python_path


def test_ensure_status_monitor_spawns_with_the_current_runtime_interpreter_not_sys_executable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Regression: a caller running from an OLD slot's sys.executable (a
    long-delayed status-monitor-reap-stale invocation whose own slot was
    superseded mid-delay) must still spawn the monitor with the CURRENT
    slot's interpreter (cfg.venv_python()), never its own stale
    sys.executable -- or the spawned monitor is itself already-superseded,
    gets immediately detected and retired by status_monitor_cli, despite
    this function reporting success."""
    from agent_worktrees import locks as _locks
    monkeypatch.setattr(m, "_monitor_lock_path", lambda: "/tmp/mon.lock")
    monkeypatch.setattr(_locks, "read_lock", lambda p: None)  # no live monitor
    monkeypatch.setattr(_locks, "lock_is_live", lambda d: False)

    current_python = _write_valid_slot(tmp_path)
    from agent_worktrees import config as _cfg
    monkeypatch.setattr(_cfg, "venv_python", lambda: current_python)

    spawned: dict[Any, Any] = {"argv": None}
    monkeypatch.setattr(m, "_spawn_detached", lambda argv: spawned.update(argv=argv) or True)

    ok = m._ensure_status_monitor()

    assert ok is True
    assert spawned["argv"][0] == str(current_python)
    assert spawned["argv"][0] != m.sys.executable


def test_ensure_status_monitor_falls_back_to_sys_executable_when_no_slot_resolves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When cfg.venv_python() can't resolve any installed slot (an unusual
    environment with nothing installed at all), fall back to this
    process's own sys.executable rather than spawning a non-existent
    path."""
    from agent_worktrees import locks as _locks
    monkeypatch.setattr(m, "_monitor_lock_path", lambda: "/tmp/mon.lock")
    monkeypatch.setattr(_locks, "read_lock", lambda p: None)
    monkeypatch.setattr(_locks, "lock_is_live", lambda d: False)

    from agent_worktrees import config as _cfg
    from pathlib import Path
    monkeypatch.setattr(_cfg, "venv_python", lambda: Path("/does/not/exist/python"))

    spawned: dict[Any, Any] = {"argv": None}
    monkeypatch.setattr(m, "_spawn_detached", lambda argv: spawned.update(argv=argv) or True)

    ok = m._ensure_status_monitor()

    assert ok is True
    assert spawned["argv"][0] == m.sys.executable


# ---------------------------------------------------------------------------
# _restart_status_monitor -- the auto-update cutover seam (consolidated-status-
# daemon Phase 1, dotfiles#1696): reap a superseded monitor + spawn the current
# one so a deploy never leaves live sessions' bars frozen.
# ---------------------------------------------------------------------------


def _wire_restart(monkeypatch: pytest.MonkeyPatch, *, lock_data: Any, live: Any, superseded: Any, spawn_ok: Any=True) -> Any:
    """Stub the lock read/liveness/supersession/spawn/terminate seams."""
    monkeypatch.setattr(m, "_monitor_lock_path", lambda: "/tmp/mon.lock")
    import agent_worktrees.locks as _locks

    monkeypatch.setattr(_locks, "read_lock", lambda p: lock_data)
    monkeypatch.setattr(_locks, "lock_is_live", lambda d: live)
    removed: dict[Any, Any] = {"n": 0}

    def _rm(p: Any) -> Any:
        removed["n"] += 1

    monkeypatch.setattr(_locks, "remove_lock", _rm)
    monkeypatch.setattr(m, "_runtime_superseded", lambda **k: superseded)
    spawned: dict[Any, Any] = {"argv": None}

    def _spawn(argv: Any) -> Any:
        spawned["argv"] = argv
        return spawn_ok

    monkeypatch.setattr(m, "_spawn_detached", _spawn)
    import agent_worktrees.procs as _procs

    reaped: dict[Any, Any] = {"pid": None}

    def _term(pid: Any) -> Any:
        reaped["pid"] = pid
        return True

    monkeypatch.setattr(_procs, "terminate_pid", _term)
    import agent_worktrees.stale_runtime_reap as _srr

    monkeypatch.setattr(_srr, "reap", lambda cfg: [])
    return spawned, reaped, removed


def test_restart_disabled_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_WORKTREES_STATUS_MONITOR", "0")
    spawned, _r, _rm = _wire_restart(monkeypatch, lock_data=None, live=False, superseded=False)
    r = m._restart_status_monitor()
    assert r["enabled"] is False
    assert r["spawned"] is False
    assert spawned["argv"] is None  # never spawned when opted out


def test_restart_reaps_superseded_and_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    spawned, reaped, removed = _wire_restart(
        monkeypatch, lock_data={"pid": 4242, "prefix": "/old/slot"}, live=True, superseded=True
    )
    r = m._restart_status_monitor()
    assert r["reaped"] == 4242  # old monitor reaped
    assert reaped["pid"] == 4242
    assert removed["n"] >= 1  # stale lock cleared
    assert r["spawned"] is True
    assert spawned["argv"][-1] == "status-monitor"  # current one spawned


def test_restart_leaves_current_monitor_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    spawned, reaped, _rm = _wire_restart(
        monkeypatch, lock_data={"pid": 999, "prefix": "/cur/slot"}, live=True, superseded=False
    )
    r = m._restart_status_monitor()
    assert r["already_current"] is True
    assert r["spawned"] is False  # no duplicate spawn
    assert reaped["pid"] is None  # never reap a current monitor
    assert spawned["argv"] is None


def test_restart_clears_dead_lock_then_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    spawned, reaped, removed = _wire_restart(
        monkeypatch, lock_data={"pid": 1, "prefix": "/x"}, live=False, superseded=False
    )  # lock present but dead
    r = m._restart_status_monitor()
    assert removed["n"] >= 1  # dead lock cleared
    assert reaped["pid"] is None  # nothing live to reap
    assert r["spawned"] is True
    assert spawned["argv"][-1] == "status-monitor"


def test_restart_explicit_candidate_interpreter_preserves_bootstrap_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import agent_worktrees.status_monitor_runtime as runtime

    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    spawned, _, _ = _wire_restart(
        monkeypatch, lock_data=None, live=False, superseded=False,
    )
    bootstrap = sys.executable
    result = runtime._restart_status_monitor(runtime_python="candidate-python")
    assert result["spawned"]
    assert spawned["argv"] == ["candidate-python", "-m", "agent_worktrees", "status-monitor"]
    assert sys.executable == bootstrap


@pytest.mark.parametrize(
    ("disabled", "already_current", "spawn_ok", "expected_rc", "summary"),
    [
        (False, False, True, 0, "spawned current monitor"),
        (False, False, False, 1, "spawn failed"),
        (True, False, False, 0, "disabled for this test run -- skipped"),
        (False, True, False, 0, "a current monitor already owns the host"),
    ],
)
def test_cmd_restart_exit_status(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], disabled: Any, already_current: Any, spawn_ok: Any, expected_rc: Any, summary: Any,
) -> None:
    if disabled:
        monkeypatch.setenv("AGENT_WORKTREES_STATUS_MONITOR", "0")
    else:
        monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    spawned, _, _ = _wire_restart(
        monkeypatch,
        lock_data={"pid": 999, "prefix": "/cur/slot"} if already_current else None,
        live=already_current,
        superseded=False,
        spawn_ok=spawn_ok,
    )
    assert m.main(["status-monitor-restart"]) == expected_rc
    assert summary in capsys.readouterr().out
    assert (spawned["argv"] is not None) is (not disabled and not already_current)


@pytest.mark.parametrize(
    ("disabled", "ensured", "expected_rc", "summary"),
    [
        (False, True, 0, "current monitor live or started"),
        (False, False, 1, "not started"),
        (True, True, 0, "disabled for this test run -- skipped"),
    ],
)
def test_cmd_ensure_uses_ordinary_ensure_boundary(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    disabled: bool, ensured: bool, expected_rc: int, summary: str,
) -> None:
    if disabled:
        monkeypatch.setenv("AGENT_WORKTREES_STATUS_MONITOR", "0")
    else:
        monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    calls: list[bool] = []

    def ensure() -> bool:
        calls.append(True)
        return ensured

    monkeypatch.setattr(m, "_ensure_status_monitor", ensure)
    monkeypatch.setattr(
        m, "_restart_status_monitor", lambda **_kwargs: pytest.fail("ensure must never reap"),
    )
    assert m.main(["status-monitor-ensure"]) == expected_rc
    assert summary in capsys.readouterr().out
    assert calls == ([] if disabled else [True])


# ---------------------------------------------------------------------------
# stale_runtime_reap.reap() wiring into _restart_status_monitor -- #4268: a
# one-shot CLI verb invocation mid-flight on a superseded runtime slot has no
# self-check of its own (only the resident monitor loop rechecks
# `_runtime_superseded` each tick), so it can wedge and pile up across every
# deploy it survives unless the cutover reap also sweeps for it, not just the
# monitor's own known lock pid. See test_stale_runtime_reap.py for the pure
# `reap()`/`summary_bits()`/`summary_suffix()` unit tests.
# ---------------------------------------------------------------------------


def test_restart_reports_stale_runtime_reaped_alongside_monitor_reap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    _wire_restart(
        monkeypatch, lock_data={"pid": 4242, "prefix": "/old/slot"}, live=True, superseded=True
    )
    import agent_worktrees.stale_runtime_reap as _srr

    monkeypatch.setattr(_srr, "reap", lambda cfg: [111, 333])

    r = m._restart_status_monitor()

    assert r["stale_runtime_reaped"] == [111, 333]
    assert r["reaped"] == 4242  # the monitor's own lock-pid reap still runs too


def test_restart_sweeps_stale_runtime_even_when_monitor_already_current(monkeypatch: pytest.MonkeyPatch) -> None:
    # The general sweep is independent of the singleton monitor's own state --
    # a wedged one-shot verb invocation can exist on an old slot even when the
    # CURRENT monitor already owns the host.
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    _wire_restart(
        monkeypatch, lock_data={"pid": 999, "prefix": "/cur/slot"}, live=True, superseded=False
    )
    import agent_worktrees.stale_runtime_reap as _srr

    monkeypatch.setattr(_srr, "reap", lambda cfg: [111])

    r = m._restart_status_monitor()

    assert r["already_current"] is True
    assert r["stale_runtime_reaped"] == [111]


def test_cmd_restart_reports_stale_runtime_reap_count(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_STATUS_MONITOR", raising=False)
    _wire_restart(monkeypatch, lock_data=None, live=False, superseded=False)
    import agent_worktrees.stale_runtime_reap as _srr

    monkeypatch.setattr(_srr, "reap", lambda cfg: [111, 222])

    rc = m.cmd_status_monitor_restart(argparse.Namespace())

    assert rc == 0
    out = capsys.readouterr().out
    assert "reaped 2 stale-runtime process(es)" in out


# ---------------------------------------------------------------------------
# schedule_delayed_daemon_health_reap / status-monitor-reap-stale --
# copilot-extensions#5453's own-sanctioned async backstop: a cutover/restart
# attempt that times out or rolls back ambiguously can leave either a stray
# duplicate daemon or zero live daemons, with nothing today reconverging on
# exactly one owner without a human running `doctor --apply-daemon-health`
# by hand. This schedules that SAME identity-verified repair automatically,
# on a delay, without ever blocking the installer or the caller.
# ---------------------------------------------------------------------------


def test_current_runtime_python_prefers_the_resolved_current_slot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    current_python = _write_valid_slot(tmp_path)
    from agent_worktrees import config as _cfg
    monkeypatch.setattr(_cfg, "venv_python", lambda: current_python)

    assert status_monitor_reap_stale.current_runtime_python() == str(current_python)


def test_current_runtime_python_validates_the_outer_application_slot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from agent_worktrees import config, status_monitor_reap_stale

    current_python = _write_valid_slot(tmp_path, sub=(".venv", "Scripts", "python.exe"))
    monkeypatch.setattr(config, "venv_python", lambda: current_python)
    assert status_monitor_reap_stale.current_runtime_python() == str(current_python)


def test_current_runtime_python_falls_back_to_sys_executable(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import config as _cfg
    from pathlib import Path
    monkeypatch.setattr(_cfg, "venv_python", lambda: Path("/does/not/exist/python"))

    assert status_monitor_reap_stale.current_runtime_python() == sys.executable


def test_current_runtime_python_rejects_a_slot_with_no_completion_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """venv_python() itself accepts any existing interpreter unconditionally
    -- a stale/corrupt current-version pointer, or a slot directory
    mid-install with no completion marker at all, must not be trusted as a
    complete, startable runtime."""
    slot = tmp_path / "versions" / "1.0.0-dev1"
    python_path = slot / "Scripts" / "python.exe"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("", encoding="utf-8")
    # No .install-complete.json written -- an in-progress/incomplete install.
    from agent_worktrees import config as _cfg
    monkeypatch.setattr(_cfg, "venv_python", lambda: python_path)

    assert status_monitor_reap_stale.current_runtime_python() == sys.executable


def test_current_runtime_python_rejects_a_marker_naming_a_different_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A completion marker that names a DIFFERENT version than its own slot
    directory (a stale marker copied/left over from a prior slot) must not
    validate that slot either."""
    import json
    slot = tmp_path / "versions" / "1.0.0-dev1"
    python_path = slot / "Scripts" / "python.exe"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("", encoding="utf-8")
    (slot / ".install-complete.json").write_text(
        json.dumps({"version": "0.9.0-dev1", "completed_at": "2026-01-01T00:00:00Z", "pid": 1}),
        encoding="utf-8",
    )
    from agent_worktrees import config as _cfg
    monkeypatch.setattr(_cfg, "venv_python", lambda: python_path)

    assert status_monitor_reap_stale.current_runtime_python() == sys.executable


def _write_marker(slot: Any, marker_text: str) -> None:
    slot.mkdir(parents=True, exist_ok=True)
    (slot / ".install-complete.json").write_text(marker_text, encoding="utf-8")


def test_current_runtime_python_rejects_a_marker_missing_required_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A marker with a matching version but missing completed_at/pid (the
    canonical schema's other two required fields, scripts/versioned_runtime.py's
    validate_marker()) must not validate -- a truncated or partially-written
    marker is exactly as untrustworthy as a missing one."""
    import json
    slot = tmp_path / "versions" / "1.0.0-dev1"
    python_path = slot / "Scripts" / "python.exe"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("", encoding="utf-8")
    _write_marker(slot, json.dumps({"version": "1.0.0-dev1"}))  # no completed_at/pid
    from agent_worktrees import config as _cfg
    monkeypatch.setattr(_cfg, "venv_python", lambda: python_path)

    assert status_monitor_reap_stale.current_runtime_python() == sys.executable


def test_current_runtime_python_rejects_a_marker_with_extra_unknown_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """The canonical schema rejects any key outside
    version/completed_at/pid/payload_hash -- an extra/unknown key signals a
    marker that doesn't match the canonical writer's own output and must
    not be trusted."""
    import json
    slot = tmp_path / "versions" / "1.0.0-dev1"
    python_path = slot / "Scripts" / "python.exe"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("", encoding="utf-8")
    _write_marker(slot, json.dumps({
        "version": "1.0.0-dev1", "completed_at": "2026-01-01T00:00:00Z",
        "pid": 1, "unexpected_extra_field": "oops",
    }))
    from agent_worktrees import config as _cfg
    monkeypatch.setattr(_cfg, "venv_python", lambda: python_path)

    assert status_monitor_reap_stale.current_runtime_python() == sys.executable


def test_current_runtime_python_rejects_a_marker_with_duplicate_json_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A marker with a duplicate JSON field (a truncated/concatenated write)
    must not validate, matching scripts/versioned_runtime.py's own
    _load_unique_json() duplicate-field rejection."""
    slot = tmp_path / "versions" / "1.0.0-dev1"
    python_path = slot / "Scripts" / "python.exe"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("", encoding="utf-8")
    _write_marker(
        slot,
        '{"version": "1.0.0-dev1", "completed_at": "2026-01-01T00:00:00Z", '
        '"pid": 1, "pid": 2}',
    )
    from agent_worktrees import config as _cfg
    monkeypatch.setattr(_cfg, "venv_python", lambda: python_path)

    assert status_monitor_reap_stale.current_runtime_python() == sys.executable


def test_current_runtime_python_rejects_a_marker_with_a_negative_pid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """pid must be a non-negative integer per the canonical schema -- a
    negative or non-integer pid (e.g. a bool, which Python's int supertype
    would otherwise let slip through an isinstance(x, int) check) must not
    validate."""
    import json
    slot = tmp_path / "versions" / "1.0.0-dev1"
    python_path = slot / "Scripts" / "python.exe"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("", encoding="utf-8")
    _write_marker(slot, json.dumps({
        "version": "1.0.0-dev1", "completed_at": "2026-01-01T00:00:00Z", "pid": -1,
    }))
    from agent_worktrees import config as _cfg
    monkeypatch.setattr(_cfg, "venv_python", lambda: python_path)

    assert status_monitor_reap_stale.current_runtime_python() == sys.executable


def test_current_runtime_python_accepts_a_marker_with_optional_payload_hash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """payload_hash is the ONE optional key the canonical schema allows
    beyond the three required fields -- a marker carrying it must still
    validate."""
    import json
    slot = tmp_path / "versions" / "1.0.0-dev1"
    python_path = slot / "Scripts" / "python.exe"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("", encoding="utf-8")
    _write_marker(slot, json.dumps({
        "version": "1.0.0-dev1", "completed_at": "2026-01-01T00:00:00Z",
        "pid": 1, "payload_hash": "abc123",
    }))
    from agent_worktrees import config as _cfg
    monkeypatch.setattr(_cfg, "venv_python", lambda: python_path)

    assert status_monitor_reap_stale.current_runtime_python() == str(python_path)


def test_current_runtime_python_does_not_fall_back_to_a_sibling_slot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """When the resolved current-version slot's own marker doesn't
    validate, fall back DIRECTLY to sys.executable -- never scan for a
    different, validated sibling slot, even when one exists right next to
    the broken one. A sibling picked that way can still be immediately
    self-retired by status_updater_cli._runtime_superseded(), which
    compares against the RAW current-version pointer value, not whichever
    slot this resolver happened to validate; under a stale pointer naming
    a newer, incomplete slot, a spawned older validated sibling would see
    itself as superseded and exit immediately, right back to zero
    monitors. sys.executable sidesteps that mismatch entirely."""
    bad_slot = tmp_path / "versions" / "2.0.0-dev1"
    bad_python = bad_slot / "Scripts" / "python.exe"
    bad_python.parent.mkdir(parents=True)
    bad_python.write_text("", encoding="utf-8")  # no marker -- invalid

    _write_valid_slot(tmp_path, version="1.0.0-dev1")  # a validated sibling exists

    from agent_worktrees import config as _cfg
    monkeypatch.setattr(_cfg, "venv_python", lambda: bad_python)

    assert status_monitor_reap_stale.current_runtime_python() == sys.executable


def test_schedule_delayed_daemon_health_reap_spawns_reap_stale_with_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    spawned: dict[Any, Any] = {"argv": None}

    def _spawn(argv: Any) -> Any:
        spawned["argv"] = argv
        return True

    monkeypatch.setattr(m, "_spawn_detached", _spawn)

    ok = status_monitor_reap_stale.schedule_delayed_daemon_health_reap(delay_seconds=42.5)

    assert ok is True
    assert spawned["argv"][-3:] == ["status-monitor-reap-stale", "--delay-seconds", "42.5"]


def test_schedule_delayed_daemon_health_reap_uses_default_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    spawned: dict[Any, Any] = {"argv": None}
    monkeypatch.setattr(m, "_spawn_detached", lambda argv: spawned.update(argv=argv) or True)

    status_monitor_reap_stale.schedule_delayed_daemon_health_reap()

    assert spawned["argv"][-2] == "--delay-seconds"
    assert float(spawned["argv"][-1]) == status_monitor_reap_stale.DEFAULT_DELAY_SECONDS


def test_schedule_delayed_daemon_health_reap_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(argv: Any) -> Any:
        raise OSError("no fork slots")

    monkeypatch.setattr(m, "_spawn_detached", _boom)

    assert status_monitor_reap_stale.schedule_delayed_daemon_health_reap() is False


def test_cmd_reap_stale_sleeps_then_applies_daemon_health(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    slept: dict[Any, Any] = {"seconds": None}
    monkeypatch.setattr(time, "sleep", lambda s: slept.update(seconds=s))

    applied: dict[Any, Any] = {"calls": 0}

    def _fake_doctor_report(*, apply: Any) -> Any:
        applied["calls"] += 1
        assert apply is True
        return {"findings": [{"kind": "duplicate_resident"}]}

    from agent_worktrees import daemon_health
    monkeypatch.setattr(daemon_health, "doctor_report", _fake_doctor_report)

    rc = status_monitor_reap_stale.cmd_status_monitor_reap_stale(
        argparse.Namespace(delay_seconds=7.0)
    )

    assert rc == 0
    assert slept["seconds"] == 7.0
    assert applied["calls"] == 1
    assert "1 finding(s)" in capsys.readouterr().out


def test_cmd_reap_stale_is_a_clean_no_op_when_nothing_to_repair(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(time, "sleep", lambda s: None)
    from agent_worktrees import daemon_health
    monkeypatch.setattr(daemon_health, "doctor_report", lambda *, apply: {"findings": []})

    rc = status_monitor_reap_stale.cmd_status_monitor_reap_stale(
        argparse.Namespace(delay_seconds=0.0)
    )

    assert rc == 0
    assert "0 finding(s)" in capsys.readouterr().out


def test_cmd_reap_stale_never_raises_on_repair_failure(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A repair-pass failure only means the duplicate-termination half
    didn't run -- it establishes nothing about whether a monitor is
    actually live. The zero-candidate recheck-and-ensure must still run
    afterward (it probes liveness independently and reports its own
    failures safely), or a repair exception would skip healing the exact
    zero-monitor state this command exists for."""
    monkeypatch.setattr(time, "sleep", lambda s: None)

    def _boom(*, apply: Any) -> Any:
        raise RuntimeError("routing dir unreadable")

    from agent_worktrees import daemon_health
    monkeypatch.setattr(daemon_health, "doctor_report", _boom)
    monkeypatch.setattr(daemon_health, "_candidates", lambda: [])
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)
    _patch_cutover_lock(monkeypatch, acquirable=True)
    ensured: dict[Any, Any] = {"calls": 0}
    monkeypatch.setattr(
        status_monitor_runtime, "_ensure_status_monitor",
        lambda: ensured.update(calls=ensured["calls"] + 1) or True,
    )

    rc = status_monitor_reap_stale.cmd_status_monitor_reap_stale(
        argparse.Namespace(delay_seconds=0.0)
    )

    assert rc == 0  # advisory, best-effort -- never fails the caller
    assert "non-fatal" in capsys.readouterr().out
    assert ensured["calls"] == 1  # still continued to the ensure step


def _patch_cutover_lock(monkeypatch: pytest.MonkeyPatch, *, acquirable: bool) -> Any:
    """Stub ``status_monitor_cutover._acquire_cutover_lock`` so tests can
    simulate the lock being free (``acquirable=True``, returns a fake lease
    with a no-op ``release()``) or already held by a genuine concurrent
    cutover (``acquirable=False``, raises ``AlreadyRunningError`` exactly
    like the real ``SingleInstance.acquire()`` does)."""
    from agent_worktrees import status_monitor_cutover as smc
    from pathlib import Path
    from single_instance_lease import AlreadyRunningError

    released: dict[Any, Any] = {"n": 0}

    class _FakeLease:
        def release(self: Any) -> Any:
            released["n"] += 1

    def _acquire(lock_root: Any, *, timeout_s: Any=0.0, poll_s: Any=0.2) -> Any:
        if acquirable:
            return _FakeLease()
        raise AlreadyRunningError(Path(lock_root) / "cutover.lock", 4242)

    monkeypatch.setattr(smc, "_acquire_cutover_lock", _acquire)
    return released


def test_ensure_monitor_helper_never_raises_when_lease_release_itself_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """The helper's own contract is "never raises" (it runs inside a
    detached, delayed repair process with no one to observe an exception)
    -- a lease.release() failure in its own finally must not escape and
    break that contract, matching activate_after_update()'s own
    nested-finally handling of the identical failure mode at the real
    cutover call site."""
    from agent_worktrees import status_monitor_cutover as smc
    from agent_worktrees import daemon_health
    monkeypatch.setattr(daemon_health, "_candidates", lambda: [])
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)
    monkeypatch.setattr(status_monitor_runtime, "_ensure_status_monitor", lambda: True)

    class _RaisingReleaseLease:
        def release(self: Any) -> Any:
            raise OSError("lock file vanished mid-release")

    monkeypatch.setattr(smc, "_acquire_cutover_lock", lambda lock_root, **k: _RaisingReleaseLease())

    outcome = status_monitor_reap_stale._ensure_monitor_if_zero_candidates_under_cutover_guard()

    assert outcome == "ensured"  # the real work still completed and was reported


def test_cmd_reap_stale_ensures_a_monitor_when_zero_candidates_survive(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The repair pass only audits/terminates EXISTING live candidates -- a
    rollback that left ZERO live monitors (the other documented ambiguous
    outcome, copilot-extensions#5453) must not stay down forever just
    because there was nothing for the identity-bound repair to terminate."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    from agent_worktrees import daemon_health
    monkeypatch.setattr(daemon_health, "doctor_report", lambda *, apply: {"findings": []})
    monkeypatch.setattr(daemon_health, "_candidates", lambda: [])
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)
    released = _patch_cutover_lock(monkeypatch, acquirable=True)

    ensured: dict[Any, Any] = {"calls": 0}
    monkeypatch.setattr(
        status_monitor_runtime, "_ensure_status_monitor",
        lambda: ensured.update(calls=ensured["calls"] + 1) or True,
    )

    rc = status_monitor_reap_stale.cmd_status_monitor_reap_stale(
        argparse.Namespace(delay_seconds=0.0)
    )

    assert rc == 0
    assert ensured["calls"] == 1
    assert released["n"] == 1  # the acquired lease was always released
    assert "ensured" in capsys.readouterr().out


def test_cmd_reap_stale_does_not_ensure_when_a_candidate_already_survives(monkeypatch: pytest.MonkeyPatch) -> None:
    """A clean repair leaving a live candidate must NOT trigger an extra
    ensure-monitor spawn -- that would risk a duplicate."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    from agent_worktrees import daemon_health
    monkeypatch.setattr(
        daemon_health, "doctor_report",
        lambda *, apply: {"findings": [{"kind": "duplicate_resident"}]},
    )
    monkeypatch.setattr(daemon_health, "_candidates", lambda: [object()])
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)
    _patch_cutover_lock(monkeypatch, acquirable=True)

    ensured: dict[Any, Any] = {"calls": 0}
    monkeypatch.setattr(
        status_monitor_runtime, "_ensure_status_monitor",
        lambda: ensured.update(calls=ensured["calls"] + 1) or True,
    )

    rc = status_monitor_reap_stale.cmd_status_monitor_reap_stale(
        argparse.Namespace(delay_seconds=0.0)
    )

    assert rc == 0
    assert ensured["calls"] == 0


def test_cmd_reap_stale_does_not_ensure_while_a_cutover_is_in_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    """A genuinely concurrent cutover (lock already held elsewhere) must be
    left entirely alone -- that attempt owns ensuring a monitor exists once
    it finishes, and racing it here (even a re-check) could start a
    duplicate right as it promotes its own successor. The non-blocking
    acquire attempt is the whole point: never wait on it, just back off."""
    from agent_worktrees import daemon_health
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(daemon_health, "doctor_report", lambda *, apply: {"findings": []})
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)
    candidates_called: dict[Any, Any] = {"n": 0}
    monkeypatch.setattr(
        daemon_health, "_candidates",
        lambda: (candidates_called.update(n=candidates_called["n"] + 1), [])[1],
    )
    _patch_cutover_lock(monkeypatch, acquirable=False)

    ensured: dict[Any, Any] = {"calls": 0}
    monkeypatch.setattr(
        status_monitor_runtime, "_ensure_status_monitor",
        lambda: ensured.update(calls=ensured["calls"] + 1) or True,
    )

    rc = status_monitor_reap_stale.cmd_status_monitor_reap_stale(
        argparse.Namespace(delay_seconds=0.0)
    )

    assert rc == 0
    assert ensured["calls"] == 0
    assert candidates_called["n"] == 0  # never even re-checked while busy

    # Directly confirm the helper genuinely observes AlreadyRunningError
    # (not some other exception silently caught by the broad except and
    # reported as "error:..." instead) -- the real regression this guards.
    outcome = status_monitor_reap_stale._ensure_monitor_if_zero_candidates_under_cutover_guard()
    assert outcome == "skipped-cutover-busy"


def test_cmd_reap_stale_ensure_failure_is_non_fatal(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(time, "sleep", lambda s: None)
    from agent_worktrees import daemon_health
    monkeypatch.setattr(daemon_health, "doctor_report", lambda *, apply: {"findings": []})
    monkeypatch.setattr(daemon_health, "_candidates", lambda: [])
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)
    _patch_cutover_lock(monkeypatch, acquirable=True)

    def _boom() -> Any:
        raise OSError("no fork slots")

    monkeypatch.setattr(status_monitor_runtime, "_ensure_status_monitor", _boom)

    rc = status_monitor_reap_stale.cmd_status_monitor_reap_stale(
        argparse.Namespace(delay_seconds=0.0)
    )

    assert rc == 0
    assert "non-fatal" in capsys.readouterr().out


def test_ensure_monitor_helper_skips_entirely_when_status_monitor_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_ensure_status_monitor()`` assumes its callers already checked
    ``_status_monitor_enabled()`` -- it does not re-check itself, so an
    operator who opted the resident monitor out
    (``AGENT_WORKTREES_STATUS_MONITOR=0``) must never have one spawned on
    their behalf by this backstop. Skip entirely, before even attempting
    the cutover lock."""
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: False)

    lock_attempted: dict[Any, Any] = {"n": 0}

    def _boom(lock_root: Any, *, timeout_s: Any=0.0, poll_s: Any=0.2) -> Any:
        lock_attempted["n"] += 1
        raise AssertionError("must not attempt the cutover lock when disabled")

    from agent_worktrees import status_monitor_cutover as smc
    monkeypatch.setattr(smc, "_acquire_cutover_lock", _boom)
    monkeypatch.setattr(
        status_monitor_runtime, "_ensure_status_monitor",
        lambda: (_ for _ in ()).throw(AssertionError("must not spawn while disabled")),
    )

    outcome = status_monitor_reap_stale._ensure_monitor_if_zero_candidates_under_cutover_guard()

    assert outcome == "skipped-disabled"
    assert lock_attempted["n"] == 0


def test_ensure_monitor_helper_works_on_darwin_despite_repair_support_being_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Identity-bound termination of a DUPLICATE daemon is unsupported on
    macOS (``daemon_health._context()`` sets ``repair_supported=False``
    there, a pre-existing, broader zdd.diagnostics/daemon_health
    limitation this module does not lift). The ZERO-candidate
    ensure-a-monitor path is a different code path entirely
    (``_ensure_status_monitor()`` never depends on identity-bound
    termination) and must still work there."""
    from agent_worktrees import daemon_health
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(daemon_health, "_candidates", lambda: [])
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)
    _patch_cutover_lock(monkeypatch, acquirable=True)
    monkeypatch.setattr(status_monitor_runtime, "_ensure_status_monitor", lambda: True)

    outcome = status_monitor_reap_stale._ensure_monitor_if_zero_candidates_under_cutover_guard()

    assert outcome == "ensured"


def test_ensure_monitor_helper_reports_an_ordinary_spawn_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_ensure_status_monitor()`` reports an ORDINARY spawn failure (e.g.
    ``Popen`` failing) by returning ``False``, not by raising -- the helper
    must not ignore that return value and report success anyway, which
    would leave the host with zero monitors while logging "ensured"."""
    from agent_worktrees import daemon_health
    monkeypatch.setattr(daemon_health, "_candidates", lambda: [])
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)
    _patch_cutover_lock(monkeypatch, acquirable=True)
    monkeypatch.setattr(status_monitor_runtime, "_ensure_status_monitor", lambda: False)

    outcome = status_monitor_reap_stale._ensure_monitor_if_zero_candidates_under_cutover_guard()

    assert outcome != "ensured"
    assert outcome.startswith("error:")


def test_ensure_monitor_helper_never_calls_doctor_report_while_holding_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recheck-and-ensure step must use the lock-free ``_candidates()``
    probe, never ``daemon_health.doctor_report()``/``apply_daemon_health()``
    -- both try to acquire this SAME cutover guard themselves (non-blocking,
    per-call), which would self-block/no-op against the lease this
    function is already holding, silently defeating the atomicity this
    helper exists to provide."""
    from agent_worktrees import daemon_health
    monkeypatch.setattr(daemon_health, "_candidates", lambda: [])
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)

    def _boom(*, apply: Any) -> Any:
        raise AssertionError(
            "must not call doctor_report() while already holding the cutover lock"
        )

    monkeypatch.setattr(daemon_health, "doctor_report", _boom)
    _patch_cutover_lock(monkeypatch, acquirable=True)
    monkeypatch.setattr(status_monitor_runtime, "_ensure_status_monitor", lambda: True)

    outcome = status_monitor_reap_stale._ensure_monitor_if_zero_candidates_under_cutover_guard()

    assert outcome == "ensured"


def test_delay_seconds_rejects_huge_finite_values() -> None:
    """A huge-but-finite float such as ``1e308`` is neither inf/nan nor
    negative, but ``time.sleep()`` still raises ``OverflowError`` for it on
    supported platforms -- argparse must reject it too, not just the
    non-finite/negative cases."""
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    status_monitor_reap_stale.add_parsers(sub)
    with pytest.raises(SystemExit):
        parser.parse_args(["status-monitor-reap-stale", "--delay-seconds", "1e308"])


def test_cmd_reap_stale_falls_back_to_default_for_a_hand_built_huge_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defense-in-depth for a direct, non-argparse call (e.g. a hand-built
    Namespace) carrying a huge-but-finite delay that would otherwise raise
    OverflowError in time.sleep()."""
    slept: dict[Any, Any] = {"seconds": None}
    monkeypatch.setattr(
        time, "sleep", lambda s: slept.update(seconds=s)
    )
    from agent_worktrees import daemon_health
    monkeypatch.setattr(daemon_health, "doctor_report", lambda *, apply: {"findings": []})

    rc = status_monitor_reap_stale.cmd_status_monitor_reap_stale(
        argparse.Namespace(delay_seconds=1e308)
    )

    assert rc == 0
    assert slept["seconds"] == status_monitor_reap_stale.DEFAULT_DELAY_SECONDS


def test_delay_seconds_rejects_non_finite_and_negative_values() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    status_monitor_reap_stale.add_parsers(sub)
    for bad in ("inf", "-inf", "nan", "-1"):
        with pytest.raises(SystemExit):
            parser.parse_args(["status-monitor-reap-stale", "--delay-seconds", bad])


def test_cmd_reap_stale_falls_back_to_default_for_a_hand_built_non_finite_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """argparse already rejects non-finite/negative values for a real CLI
    invocation (see the test above); this guards the lower-level function
    itself against a direct, non-argparse call (e.g. a hand-built
    Namespace) with the same OverflowError/hang a raw inf/nan would
    otherwise cause in time.sleep()."""
    slept: dict[Any, Any] = {"seconds": None}
    monkeypatch.setattr(
        time, "sleep", lambda s: slept.update(seconds=s)
    )
    from agent_worktrees import daemon_health
    monkeypatch.setattr(daemon_health, "doctor_report", lambda *, apply: {"findings": []})

    rc = status_monitor_reap_stale.cmd_status_monitor_reap_stale(
        argparse.Namespace(delay_seconds=float("inf"))
    )

    assert rc == 0
    assert slept["seconds"] == status_monitor_reap_stale.DEFAULT_DELAY_SECONDS


def test_reap_stale_registered_and_exposes_delay_flag() -> None:
    assert m.COMMAND_MAP["status-monitor-reap-stale"] is m.cmd_status_monitor_reap_stale
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    status_monitor_reap_stale.add_parsers(sub)
    args = parser.parse_args(["status-monitor-reap-stale", "--delay-seconds", "5"])
    assert args.delay_seconds == 5.0


def test_installer_after_update_schedules_async_reap_regardless_of_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    """The installer seam (status_monitor_cutover.activate_after_update) must
    schedule the async backstop whenever it actually attempts a restart or
    cutover -- never only on success, since an ambiguous rollback is exactly
    the case this backstop exists for -- and must never block on it."""
    from agent_worktrees import status_monitor_cutover as smc

    scheduled: dict[Any, Any] = {"n": 0}
    monkeypatch.setattr(
        status_monitor_reap_stale, "schedule_delayed_daemon_health_reap",
        lambda *a, **k: scheduled.update(n=scheduled["n"] + 1),
    )
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)
    monkeypatch.setattr(smc, "_monitor_lock_is_live", lambda: False)
    monkeypatch.setattr(
        status_monitor_runtime, "_restart_status_monitor", lambda: {"spawned": True}
    )

    summary = smc.activate_after_update(monitor_was_live=True)

    assert summary["action"] == "restart"
    assert scheduled["n"] == 1


def test_installer_after_update_does_not_schedule_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import status_monitor_cutover as smc

    scheduled: dict[Any, Any] = {"n": 0}
    monkeypatch.setattr(
        status_monitor_reap_stale, "schedule_delayed_daemon_health_reap",
        lambda *a, **k: scheduled.update(n=scheduled["n"] + 1),
    )
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: False)

    summary = smc.activate_after_update(monitor_was_live=True)

    assert summary["enabled"] is False
    assert scheduled["n"] == 0


def test_installer_after_update_does_not_schedule_when_nothing_was_live(monkeypatch: pytest.MonkeyPatch) -> None:
    """No prior monitor and no routed monitor: a genuine cold start with
    nothing to reconcile -- scheduling the backstop here would just be a
    wasted detached process for every ordinary first-ever activation."""
    from agent_worktrees import status_monitor_cutover as smc

    scheduled: dict[Any, Any] = {"n": 0}
    monkeypatch.setattr(
        status_monitor_reap_stale, "schedule_delayed_daemon_health_reap",
        lambda *a, **k: scheduled.update(n=scheduled["n"] + 1),
    )
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)
    monkeypatch.setattr(smc, "_monitor_lock_is_live", lambda: False)

    summary = smc.activate_after_update(monitor_was_live=False)

    assert summary["action"] == "noop"
    assert scheduled["n"] == 0


def test_installer_after_update_schedules_even_on_an_unexpected_cutover_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unexpected exception escaping stale recovery, orchestration, or
    the lease release itself must still schedule the backstop -- the
    installer wrapper treats a raised exception from this whole function
    as a non-fatal failure, so an exception that skips the schedule call
    would leave an ambiguous daemon state unhealed, exactly the failure
    mode this backstop exists to cover."""
    from agent_worktrees import status_monitor_cutover as smc
    monkeypatch.setattr(guarded_recovery, "enabled", lambda: False)

    scheduled: dict[Any, Any] = {"n": 0}
    monkeypatch.setattr(
        status_monitor_reap_stale, "schedule_delayed_daemon_health_reap",
        lambda *a, **k: scheduled.update(n=scheduled["n"] + 1),
    )
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)
    monkeypatch.setattr(smc, "_monitor_lock_is_live", lambda: True)
    monkeypatch.setattr(smc, "_monitor_control_url_from_route", lambda: "http://x")

    class _FakeLease:
        def release(self: Any) -> Any:
            pass

    monkeypatch.setattr(smc, "_acquire_cutover_lock", lambda lock_root: _FakeLease())
    monkeypatch.setattr(
        breadcrumb, "read_breadcrumb", lambda *a, **k: None,
    )

    def _boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("unexpected orchestration failure")

    monkeypatch.setattr(breadcrumb, "recover_stale_cutover", _boom)

    with pytest.raises(RuntimeError, match="unexpected orchestration failure"):
        smc.activate_after_update(monitor_was_live=True)

    assert scheduled["n"] == 1


def test_installer_after_update_schedules_even_when_lease_release_itself_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``lease.release()`` failure must not itself skip scheduling the
    backstop -- the two must run in independent (nested) ``finally``
    blocks, not sequentially in the same one, or a release exception would
    propagate past the scheduler call and leave it never invoked."""
    from agent_worktrees import status_monitor_cutover as smc
    monkeypatch.setattr(guarded_recovery, "enabled", lambda: False)

    scheduled: dict[Any, Any] = {"n": 0}
    monkeypatch.setattr(
        status_monitor_reap_stale, "schedule_delayed_daemon_health_reap",
        lambda *a, **k: scheduled.update(n=scheduled["n"] + 1),
    )
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)
    monkeypatch.setattr(smc, "_monitor_lock_is_live", lambda: True)
    monkeypatch.setattr(smc, "_monitor_control_url_from_route", lambda: "http://x")

    class _RaisingReleaseLease:
        def release(self: Any) -> Any:
            raise OSError("lock file vanished mid-release")

    monkeypatch.setattr(smc, "_acquire_cutover_lock", lambda lock_root: _RaisingReleaseLease())
    monkeypatch.setattr(breadcrumb, "read_breadcrumb", lambda *a, **k: None)
    monkeypatch.setattr(
        breadcrumb, "recover_stale_cutover", lambda *a, **k: {"recovered": False},
    )
    monkeypatch.setattr(smc, "_reap_abandoned_passive", lambda *a, **k: None)

    def _boom_orchestrator(*a: Any, **k: Any) -> Any:
        raise RuntimeError("orchestrator never even got constructed")

    monkeypatch.setattr(smc, "CutoverOrchestrator", _boom_orchestrator)

    with pytest.raises(OSError, match="lock file vanished mid-release"):
        smc.activate_after_update(monitor_was_live=True)

    assert scheduled["n"] == 1


def test_installers_invoke_monitor_cutover_after_activation() -> None:
    # Graceful-cutover Phase 1 contract: BOTH runtime installers must invoke the
    # post-activation cutover helper, or a live status-monitor silently regresses
    # to a hard restart / frozen bars path. Pin it so an installer refactor can't
    # drop it.
    from pathlib import Path

    scripts = Path(cast(str, m.__file__)).resolve().parents[2] / "scripts"
    for name in ("install.ps1", "install.sh"):
        text = (scripts / name).read_text("utf-8")
        assert "status_monitor_cutover" in text, (
            f"{name} must invoke the status-monitor cutover helper after "
            "activating the new runtime slot"
        )


def _elect_monitor_for_one_iteration(monkeypatch: pytest.MonkeyPatch) -> Any:
    from agent_worktrees import runtime_monitor_identity, self_retire, status_monitor_cutover as smc

    retired = iter([False, True, True])
    monkeypatch.setattr(smc, "active_generation_for_pid", lambda pid: 42)
    monkeypatch.setattr(self_retire, "is_superseded", lambda *args, **kwargs: next(retired, True))
    monkeypatch.setattr(
        runtime_monitor_identity, "publish_lock",
        lambda path, *, extra, routing_held=False: m.locks.write_lock(path, extra=extra),
    )


def _repository_map_ready(handle: Any, request: Any) -> Any:
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        result = handle("repos-map-read", request)
        if result.get("ok"):
            return result
        time.sleep(.005)
    pytest.fail(f"repository map did not become ready: {result}")


@pytest.mark.parametrize("first_failure", ["sqlite", "election", "persistent"])
def test_status_monitor_does_not_acknowledge_failed_authority_and_retries_before_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_failure: Any,
) -> None:
    import sqlite3

    from agent_worktrees import self_retire, status_monitor_cutover as smc
    from agent_worktrees.worktrees_projection import WorktreesProjection

    monkeypatch.setattr(m, "_monitor_lock_path", lambda: tmp_path / "status-monitor.lock")
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(m, "_load_hook_client_module", lambda: None)
    monkeypatch.setattr(m.locks, "write_lock", lambda _path, extra=None: True)
    elected: list[Any] = [first_failure != "election"]
    monkeypatch.setattr(smc, "active_generation_for_pid", lambda pid: 42 if elected[0] else None)
    monkeypatch.setattr("agent_worktrees.runtime_monitor_identity.publish_lock", lambda *a, **k: True)
    monkeypatch.setattr(smc, "clear_route_if_owner", lambda pid: False)
    monkeypatch.setattr(self_retire, "is_superseded", lambda *args, **kwargs: False)
    monkeypatch.setattr(m.status_monitor_cli, "sweep_mux_pane_args", lambda: None)
    monkeypatch.setattr(m.status_monitor_cli, "_wake_interruptible_wait", lambda *a, **k: None)
    monkeypatch.setattr(
        m.loop_governance_mod, "LoopGovernance",
        lambda: type("Governance", (), {"recheck": lambda self, checkpoint: {"status": "ready"}})(),
    )
    activate = WorktreesProjection.activate
    attempts: list[Any] = []

    def fail_once(store: Any, **kwargs: Any) -> Any:
        attempts.append(store.generation)
        if first_failure == "persistent" or (len(attempts) == 1 and first_failure == "sqlite"):
            raise sqlite3.OperationalError("fixture authority locked")
        return activate(store, **kwargs)

    monkeypatch.setattr(WorktreesProjection, "activate", fail_once)
    replies: list[Any] = []
    handles: list[Any] = []

    class Control:
        port = 12345

        def __init__(self: Any, handle: Any, **kwargs: Any) -> None:
            handles.append(handle)

        def start(self: Any) -> Any:
            replies.append(handles[0]("promote", {}))
            health = handles[0]("health", {})
            assert health["published"] is False
            assert health["worktrees"]["status"] == ("unready" if not attempts else "unavailable")
            elected[0] = True

        def current_read_count(self: Any, action: Any="worktrees-read") -> Any:
            return 0

        def close(self: Any) -> Any:
            pass

    monkeypatch.setattr(smc, "ControlServer", Control)
    swept: list[Any] = []

    def sweep(*args: Any, **kwargs: Any) -> Any:
        assert len(attempts) == (1 if first_failure == "election" else 2)
        assert handles[0]("health", {})["worktrees"]["status"] == "ready"
        replies.append(handles[0]("promote", {}))
        swept.append(True)
        handles[0]("shutdown", {})
        return 1

    monkeypatch.setattr(m, "_monitor_sweep", sweep)
    waits: list[Any] = []
    if first_failure == "persistent":
        def wait(event: Any, interval: Any) -> Any:
            waits.append(event.is_set())
            event.clear()
            if len(waits) == 2:
                handles[0]("shutdown", {})

        monkeypatch.setattr(m.status_monitor_cli, "_wake_interruptible_wait", wait)
    assert m.cmd_status_monitor(argparse.Namespace(interval=2, passive=True)) == 0
    if first_failure == "persistent":
        assert swept == []
        assert len(attempts) == 3
        assert waits == [True, False]
        return
    assert replies == [
        {"adopted": False, "error": "current-roster authority unavailable"}, {"adopted": True},
    ]
    assert swept == [True]


def test_promotion_refuses_failed_discovery_without_advertising_ready_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import status_monitor_cutover as smc

    monkeypatch.setattr(m, "_monitor_lock_path", lambda: tmp_path / "status-monitor.lock")
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(m, "_load_hook_client_module", lambda: None)
    monkeypatch.setattr(smc, "active_generation_for_pid", lambda pid: 42)
    monkeypatch.setattr(smc, "clear_route_if_owner", lambda pid: False)
    monkeypatch.setattr("agent_worktrees.runtime_monitor_identity.publish_lock", lambda *a, **k: False)
    monkeypatch.setattr(
        m, "_monitor_sweep", lambda *a, **k: pytest.fail("failed promotion admitted a sweep"),
    )
    replies: list[Any] = []

    class Control:
        port = 12345

        def __init__(self: Any, handle: Any, **kwargs: Any) -> None:
            self.handle = handle

        def start(self: Any) -> Any:
            replies.append(self.handle("promote", {}))
            assert self.handle("health", {})["published"] is False
            self.handle("shutdown", {})

        def current_read_count(self: Any, action: Any="worktrees-read") -> Any:
            return 0

        def close(self: Any) -> Any:
            pass

    monkeypatch.setattr(smc, "ControlServer", Control)
    assert m.cmd_status_monitor(argparse.Namespace(interval=1, passive=True)) == 0
    assert replies == [{"adopted": False, "error": "monitor discovery publication refused"}]


def test_guarded_undrain_reuses_native_routing_custody_in_actual_monitor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager
    from zdd import routing
    from agent_worktrees import status_monitor_cutover as smc
    from agent_worktrees import status_monitor_recovery_contract as recovery

    directory = tmp_path / "status-monitor-routing"
    monkeypatch.setattr("agent_worktrees.runtime_identity.PROCESS_GENERATION", "a" * 32)
    monkeypatch.setattr("agent_worktrees.status_monitor_health.PROCESS_GENERATION", "a" * 32)
    monkeypatch.setattr(m, "_monitor_lock_path", lambda: tmp_path / "status-monitor.lock")
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(m, "_load_hook_client_module", lambda: None)
    monkeypatch.setattr(m.locks, "write_lock", lambda _path, extra=None: True)
    monkeypatch.setattr(m.locks, "process_start_time", lambda pid: "1001")
    monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda pid: "1001")
    monkeypatch.setattr(smc, "routing_dir", lambda *a: directory)
    monkeypatch.setattr(smc, "active_generation_for_pid", lambda pid: 42)
    monkeypatch.setattr(smc, "clear_route_if_owner", lambda pid: False)
    monkeypatch.setattr(m, "_monitor_sweep", lambda *a, **k: pytest.fail("shutdown should precede sweep"))
    native_lock = routing._file_routing_lock
    locked: dict[Any, Any] = {"value": False}
    replies: list[Any] = []

    @contextmanager
    def file_lock(*args: Any, **kwargs: Any) -> Any:
        assert not locked["value"], "guarded undrain reacquired its held native routing lock"
        with native_lock(*args, **kwargs):
            locked["value"] = True
            try:
                yield
            finally:
                locked["value"] = False

    monkeypatch.setattr(routing, "_file_routing_lock", file_lock)

    class Control:
        port = 12345

        def __init__(self: Any, handle: Any, **kwargs: Any) -> None:
            self.handle = handle

        def start(self: Any) -> Any:
            route = routing.publish_active(
                directory, bind="127.0.0.1", port=self.port, pid=os.getpid(),
                process_start_time=m.locks.process_start_time(os.getpid()),
            )
            assert self.handle("promote", {}) == {"adopted": True}
            health = self.handle("health", {})
            self.handle("drain", {"timeout": 0.01, "poll": 0.01})
            assert route.pid is not None and route.process_start_time is not None
            replies.append(self.handle(recovery.ACTION, {
                "contractVersion": 1,
                "expectedReceiver": recovery.ReceiverIdentity(
                    route.pid, route.process_start_time, health["runtime_generation"],
                ).to_dict(),
                "expectedRoute": route.to_dict(),
            }))
            self.handle("shutdown", {})

        def current_read_count(self: Any, action: Any="worktrees-read") -> Any:
            return 0

        def close(self: Any) -> Any:
            pass

    monkeypatch.setattr(smc, "ControlServer", Control)
    assert m.cmd_status_monitor(argparse.Namespace(interval=1, passive=True)) == 0
    assert replies[0]["status"] == "undrained" and not locked["value"], replies


@pytest.mark.parametrize("late", ["demand", "retirement", "route"])
def test_idle_exit_rechecks_new_conditions_after_acquiring_cutover_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late: Any) -> None:
    from zdd import lifecycle

    from agent_worktrees import monitor_roots, self_retire, status_monitor_cutover as smc
    from agent_worktrees import runtime_monitor_retirements as retirements
    from agent_worktrees.status_monitor_handover import MonitorHandover

    state: dict[Any, Any] = {"acquired": False, "released": False, "generation": 42, "waits": 0}
    handles: list[Any] = []
    monkeypatch.setattr(m, "_monitor_lock_path", lambda: tmp_path / "status-monitor.lock")
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(m, "_load_hook_client_module", lambda: None)
    monkeypatch.setattr(smc, "publish_route", lambda *a, **k: None)
    monkeypatch.setattr(smc, "clear_route_if_owner", lambda pid: False)
    monkeypatch.setattr(smc, "routing_dir", lambda: tmp_path / "routing")
    monkeypatch.setattr(smc, "active_generation_for_pid", lambda pid: state["generation"])
    monkeypatch.setattr(self_retire, "is_superseded", lambda *a, **k: False)
    monkeypatch.setattr("agent_worktrees.runtime_monitor_identity.publish_lock", lambda *a, **k: True)
    monkeypatch.setattr(m.status_monitor_cli, "sweep_mux_pane_args", lambda: None)
    monkeypatch.setattr(m, "_monitor_sweep", lambda *a, **k: 0)
    monkeypatch.setattr(
        monitor_roots, "live_picker_projects",
        lambda: {"late-demand"} if state["acquired"] and late == "demand" else set(),
    )
    monkeypatch.setattr(m.list_cache, "recent_demand_projects", lambda: set())

    def refresh(self: Any, **kwargs: Any) -> Any:
        self.pending = state["acquired"] and late == "retirement"

    monkeypatch.setattr(retirements.ResidentRetirements, "refresh", refresh)

    def acquire(self: Any, directory: Any) -> Any:
        state["acquired"] = True
        if late == "route":
            state["generation"] = None
        return types.SimpleNamespace(release=lambda: state.update(released=True))

    monkeypatch.setattr(MonitorHandover, "idle_guard", acquire)

    class Control:
        port = 12345

        def __init__(self: Any, handle: Any, **kwargs: Any) -> None:
            handles.append(handle)

        def start(self: Any) -> Any:
            pass

        def current_read_count(self: Any, action: Any="worktrees-read") -> Any:
            return 0

        def close(self: Any) -> Any:
            pass

    monkeypatch.setattr(smc, "ControlServer", Control)

    def wait(event: Any, interval: Any) -> Any:
        state["waits"] += 1
        if state["acquired"]:
            assert state["released"]
            assert handles[0]("health", {})["status"] == "ready"
            handles[0]("shutdown", {})
        else:
            assert state["waits"] < 10, "fixture never reached voluntary idle retirement"
            time.sleep(0.02)

    monkeypatch.setattr(m.status_monitor_cli, "_wake_interruptible_wait", wait)
    assert m.cmd_status_monitor(argparse.Namespace(interval=1)) == 0
    assert state["acquired"] and state["released"]
    exits = [event for event in lifecycle.read_events(tmp_path / "routing")
             if event["action"] == "monitor-exit"]
    assert [event["detail"]["phase"] for event in exits] == ["cleanup-begin", "cleanup-complete"]
    assert all(event["detail"]["reason"] == "shutdown-requested" for event in exits)
    checks = exits[0]["detail"]["last_idle_eligibility"]
    blocker = {"demand": "picker", "retirement": "retirement", "route": "active-route"}[late]
    assert list(checks)[-1] == blocker and checks[blocker] is False


@pytest.mark.parametrize("kind,idle_gap", [
    ("preToolUse", False), ("postToolUse", False), ("readHookDemand", False), ("readHookDemand", True),
    ("worktreeChanged", False), ("worktreeChanged", True),
])
def test_idle_exit_retains_recent_completed_tool_hooks_then_expires(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: Any, idle_gap: Any) -> None:
    from zdd import lifecycle

    from agent_worktrees import hook_ipc, monitor_roots, resident_push, self_retire, status_monitor_cutover as smc
    from agent_worktrees import runtime_monitor_retirements as retirements
    from agent_worktrees.status_monitor_handover import MonitorHandover

    clock: dict[Any, Any] = {"now": 0.0, "advanced": 0}
    sweeps, servers, replies, changes = [], [], [], []
    gap: dict[Any, Any] = {"guard": False, "injected": False}
    entered, finished = threading.Event(), threading.Event()
    late_callers: list[Any] = []
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(m, "_monitor_lock_path", lambda: tmp_path / "status-monitor.lock")
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(m, "_load_hook_client_module", lambda: object())
    monkeypatch.setattr(m.git_ops, "_windows_observation", lambda: False)
    monkeypatch.setattr(smc, "publish_route", lambda *a, **k: None)
    monkeypatch.setattr(smc, "clear_route_if_owner", lambda pid: False)
    monkeypatch.setattr(smc, "routing_dir", lambda: tmp_path / "routing")
    monkeypatch.setattr(smc, "active_generation_for_pid", lambda pid: 42)
    monkeypatch.setattr(self_retire, "is_superseded", lambda *a, **k: False)
    monkeypatch.setattr("agent_worktrees.runtime_monitor_identity.publish_lock", lambda *a, **k: True)
    monkeypatch.setattr(m.status_monitor_cli, "sweep_mux_pane_args", lambda: None)
    monkeypatch.setattr(monitor_roots, "live_picker_projects", lambda: set())
    monkeypatch.setattr(m.list_cache, "recent_demand_projects", lambda: set())
    monkeypatch.setattr(retirements.ResidentRetirements, "refresh",
                        lambda self, **kwargs: setattr(self, "pending", False))
    def idle_guard(*args: Any) -> Any:
        gap["guard"] = True
        return types.SimpleNamespace(release=lambda: gap.update(guard=False))

    monkeypatch.setattr(MonitorHandover, "idle_guard", idle_guard)
    monkeypatch.setattr(m, "_resident_hook_decision", lambda *a, **k: {})

    class Policy:
        def __init__(self: Any, client: Any) -> None:
            pass

        def ready(self: Any) -> Any:
            return True

        def plugin_related_anchors(self: Any) -> Any:
            return []

        def mutation_targets(self: Any, payload: Any) -> Any:
            return []

    monkeypatch.setattr(m, "_ResidentHookPolicy", Policy)
    endpoint = tmp_path / "hook-endpoint.json"

    def dial(server: Any) -> Any:
        if kind in {"readHookDemand", "worktreeChanged"}:
            import socket

            with socket.create_connection(server.server.server_address, timeout=1) as conn:
                conn.sendall(json.dumps({
                    "version": 1, "token": server.token, "kind": kind,
                    "hook_generation": server.generation, "deadline": time.time() + 1,
                    **({"payload": {"cwd": str(tmp_path)}} if kind == "worktreeChanged" else {}),
                }).encode() + b"\n")
                assert conn.recv(1) == b""
            replies.append(server.has_recent_hook_demand())
        else:
            replies.append(hook_ipc.send_best_effort(
                kind, {"toolName": "edit" if kind == "preToolUse" else "view"},
                lock_path=endpoint,
            ))
        deadline = time.monotonic() + 2
        while server.active_handler_count():
            assert time.monotonic() < deadline, "hook response did not settle"
            time.sleep(.005)

    class Server(hook_ipc.HookIpcServer):
        def __init__(self: Any, decide: Any, **kwargs: Any) -> None:
            changed = kwargs.get("worktree_changed")
            if kind == "worktreeChanged":
                def record_change(cwd: Any) -> Any:
                    changes.append(cwd)
                    if changed is not None:
                        changed(cwd)
                kwargs["worktree_changed"] = record_change
            super().__init__(decide, **kwargs)
            self._clock = lambda: clock["now"]
            servers.append(self)

        def start(self: Any) -> Any:
            super().start()
            endpoint.write_text(json.dumps(self.rendezvous()), encoding="utf-8")
            dial(self)

        def _on_read_demand(self: Any, request: Any) -> Any:
            if gap["injected"]:
                entered.set()
            try:
                super()._on_read_demand(request)
            finally:
                if gap["injected"]:
                    finished.set()

        def _on_worktree_changed(self: Any, request: Any) -> Any:
            if gap["injected"]:
                entered.set()
            try:
                super()._on_worktree_changed(request)
            finally:
                if gap["injected"]:
                    finished.set()

        def has_recent_hook_demand(self: Any) -> Any:
            recent = super().has_recent_hook_demand()
            if idle_gap and gap["guard"] and not recent and not gap["injected"]:
                gap["injected"] = True
                caller = threading.Thread(target=dial, args=(self,))
                late_callers.append(caller)
                caller.start()
                assert entered.wait(2), "notice did not reach the final-check gap"
                assert finished.wait(2), "notice did not settle within the receiver bound"
            return recent

    monkeypatch.setattr(hook_ipc, "HookIpcServer", Server)

    class Control:
        port = 12345

        def __init__(self: Any, handle: Any, **kwargs: Any) -> None:
            pass

        def start(self: Any) -> Any:
            pass

        def current_read_count(self: Any, action: Any="worktrees-read") -> Any:
            return 0

        def close(self: Any) -> Any:
            pass

    monkeypatch.setattr(smc, "ControlServer", Control)

    def sweep(*args: Any, **kwargs: Any) -> Any:
        sweeps.append(clock["now"])
        swept_projects.append(set(kwargs["picker_projects"]))
        return 0

    swept_projects: list[Any] = []
    monkeypatch.setattr(
        resident_push, "changed_path_project",
        lambda path, **_kw: "changed-project" if path == str(tmp_path) else None,
    )
    monkeypatch.setattr(m, "_monitor_sweep", sweep)
    deadline = None

    def wait(event: Any, interval: Any) -> Any:
        nonlocal deadline
        if deadline is None:
            deadline = time.monotonic() + 5
        assert time.monotonic() < deadline, "monitor did not reach true idle expiry"
        assert not [event for event in lifecycle.read_events(tmp_path / "routing")
                    if event["action"] == "monitor-exit"], "hot sweeps must not write exit diagnostics"
        if len(sweeps) > clock["advanced"]:
            clock["advanced"] = len(sweeps)
            clock["now"] += 30
            if clock["now"] == 90:
                dial(servers[0])
        else:
            time.sleep(.005)

    monkeypatch.setattr(m.status_monitor_cli, "_wake_interruptible_wait", wait)
    try:
        assert m.cmd_status_monitor(argparse.Namespace(interval=1)) == 0
    finally:
        for caller in late_callers:
            caller.join(timeout=2)
            assert not caller.is_alive()
    assert replies == ([True, True, False] if idle_gap else [True, True])
    assert gap["injected"] is idle_gap
    assert changes == ([str(tmp_path), str(tmp_path)] if kind == "worktreeChanged" else [])
    assert sweeps == list(range(0, 271, 30))
    # Each change event republishes its project without renewing demand: idle
    # expiry above is unchanged. This stub never publishes, so each event is
    # retried for a bounded number of sweeps rather than lost.
    from agent_worktrees import worktrees_runtime as worktrees_runtime_module

    retries = range(worktrees_runtime_module._CHANGED_RETRY_SWEEPS)
    changed_at = {event + n for event in (0, 3) for n in retries} if kind == "worktreeChanged" else set()
    assert swept_projects == [
        {"changed-project"} if index in changed_at else set() for index in range(len(sweeps))
    ]
    exits = [event for event in lifecycle.read_events(tmp_path / "routing")
             if event["action"] == "monitor-exit"]
    assert [event["detail"]["phase"] for event in exits] == ["cleanup-begin", "cleanup-complete"]
    assert all(event["detail"]["reason"] == "idle-no-demand" for event in exits)
    checks = exits[0]["detail"]["last_idle_eligibility"]
    assert list(checks)[-1] == "recent-tool-hook" and all(checks.values())


@pytest.mark.parametrize("reopen", [None, "undrain", "promote"])
def test_idle_exit_releases_installer_guard_while_late_accepted_read_drains(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reopen: Any) -> None:
    from zdd import lifecycle

    from agent_worktrees import monitor_roots, self_retire, status_monitor_cutover as smc
    from agent_worktrees import runtime_monitor_retirements as retirements
    from agent_worktrees.worktrees_runtime import WorktreesRuntime

    directory = tmp_path / "status-monitor-routing"
    accepted, finish = threading.Event(), threading.Event()
    state: dict[Any, Any] = {"closed": False, "waits": 0, "guard_available": False, "reopened": False, "superseded": False}
    servers, clients, results = [], [], []
    monkeypatch.setattr(m, "_monitor_lock_path", lambda: tmp_path / "status-monitor.lock")
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(m, "_load_hook_client_module", lambda: None)
    monkeypatch.setattr(smc, "routing_dir", lambda *a: directory)
    monkeypatch.setattr(smc, "publish_route", lambda *a, **k: None)
    monkeypatch.setattr(smc, "clear_route_if_owner", lambda pid: False)
    monkeypatch.setattr(smc, "active_generation_for_pid", lambda pid: 42)
    monkeypatch.setattr(self_retire, "is_superseded", lambda *a, **k: state["superseded"])
    monkeypatch.setattr("agent_worktrees.runtime_monitor_identity.publish_lock", lambda *a, **k: True)
    monkeypatch.setattr(m.status_monitor_cli, "sweep_mux_pane_args", lambda: None)
    monkeypatch.setattr(m, "_monitor_sweep", lambda *a, **k: 0)
    monkeypatch.setattr(monitor_roots, "live_picker_projects", lambda: set())
    monkeypatch.setattr(m.list_cache, "recent_demand_projects", lambda: set())
    monkeypatch.setattr(
        retirements.ResidentRetirements, "refresh",
        lambda self, **kwargs: setattr(self, "pending", False),
    )
    native_control = smc.ControlServer

    def control(handle: Any, **kwargs: Any) -> Any:
        def held_read(action: Any, payload: Any) -> Any:
            if action == "worktrees-read":
                accepted.set()
                assert finish.wait(3), "accepted request never drained"
                return {"ok": True}
            return handle(action, payload)

        server = native_control(held_read, token="idle-race-test", **kwargs)
        servers.append(server)
        return server

    monkeypatch.setattr(smc, "ControlServer", control)
    close_admission = WorktreesRuntime.close_admission

    def close_with_late_request(runtime: Any, reason: Any) -> Any:
        if reason == "draining" and not state["closed"]:
            state["closed"] = True
            server = servers[0]
            client = smc.ControlClient(
                f"http://127.0.0.1:{server.port}", token=server.token, timeout=3,
            )
            thread = threading.Thread(
                target=lambda: results.append(client._request("worktrees-read", {})),
            )
            clients.append(thread)
            thread.start()
            assert accepted.wait(2), "real receiver did not accept the late read"
            assert server.current_read_count() == 1
        return close_admission(runtime, reason)

    monkeypatch.setattr(WorktreesRuntime, "close_admission", close_with_late_request)

    def wait(event: Any, interval: Any) -> Any:
        state["waits"] += 1
        assert state["waits"] < 12, "monitor never retired after accepted work drained"
        if not state["closed"]:
            time.sleep(.02)
            return
        assert servers[0].handle("health", {})["status"] == "draining"
        if not finish.is_set():
            assert servers[0].current_read_count() == 1
            # A real second installer can take the native gate before the read ends.
            guard = smc._acquire_cutover_lock(directory, timeout_s=0)
            try:
                state["guard_available"] = True
                assert servers[0].current_read_count() == 1
            finally:
                guard.release()
                finish.set()
            clients[0].join(timeout=2)
            assert not clients[0].is_alive()
            if reopen:
                expected = {"draining": False} if reopen == "undrain" else {"adopted": True}
                assert servers[0].handle(reopen, {}) == expected
                assert servers[0].handle("health", {})["status"] == "ready"
                state.update(reopened=True, superseded=True)

    monkeypatch.setattr(m.status_monitor_cli, "_wake_interruptible_wait", wait)
    try:
        assert m.cmd_status_monitor(argparse.Namespace(interval=1)) == 0
        assert state["guard_available"]
        assert results == [{"ok": True}]
        exits = [event for event in lifecycle.read_events(directory)
                 if event["action"] == "monitor-exit"]
        assert [event["detail"]["phase"] for event in exits] == ["cleanup-begin", "cleanup-complete"]
        expected_reason = "superseded-route" if reopen else "idle-no-demand"
        assert all(event["detail"]["reason"] == expected_reason for event in exits)
        assert state["reopened"] is bool(reopen)
    finally:
        finish.set()
        for thread in clients:
            thread.join(timeout=3)


def test_status_monitor_keeps_repository_map_available_until_handoff_is_ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import self_retire, status_monitor_cutover as smc

    monkeypatch.setattr(m, "_monitor_lock_path", lambda: tmp_path / "status-monitor.lock")
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(m, "_load_hook_client_module", lambda: None)
    monkeypatch.setattr(m.locks, "write_lock", lambda _path, extra=None: True)
    elected: list[Any] = [42]
    monkeypatch.setattr(smc, "active_generation_for_pid", lambda pid: elected[0])
    monkeypatch.setattr("agent_worktrees.runtime_monitor_identity.publish_lock", lambda *a, **k: True)
    monkeypatch.setattr(smc, "clear_route_if_owner", lambda pid: False)
    monkeypatch.setattr(self_retire, "is_superseded", lambda *args, **kwargs: False)
    monkeypatch.setattr(m.status_monitor_cli, "sweep_mux_pane_args", lambda: None)
    monkeypatch.setattr(m.status_monitor_cli, "_wake_interruptible_wait", lambda *a, **kw: None)
    monkeypatch.setattr(
        m.loop_governance_mod, "LoopGovernance",
        lambda: type("Governance", (), {"recheck": lambda self, checkpoint: {"status": "ready"}})(),
    )
    handles, generations = [], []
    request: dict[Any, Any] = {"repository_map_version": 1, "scope": str(tmp_path.resolve())}

    class Control:
        port = 12345

        def __init__(self: Any, handle: Any, **kwargs: Any) -> None:
            handles.append(handle)

        def start(self: Any) -> Any:
            assert handles[0]("promote", {})["adopted"]

        def current_read_count(self: Any, action: Any="worktrees-read") -> Any:
            return 0

        def close(self: Any) -> Any:
            assert handles[0]("repos-map-read", request)["ok"] is False

    monkeypatch.setattr(smc, "ControlServer", Control)

    def sweep(*args: Any, **kwargs: Any) -> Any:
        result = _repository_map_ready(handles[0], request)
        assert result["ok"], result
        generations.append(result["projection"]["generation"])
        if len(generations) == 1:
            elected[0] = None
            assert handles[0]("repos-map-read", request)["ok"] is True
            health = handles[0]("health", {})
            assert health["worktrees"]["status"] == "ready"
            assert health["repositories"]["admitting"] is True
            elected[0] = 42
        else:
            assert len(generations) == 2 and generations[1] == generations[0]
            assert handles[0]("shutdown", {}) == {"shutdown": True}
            elected[0] = None
        return 1

    monkeypatch.setattr(m, "_monitor_sweep", sweep)
    assert m.cmd_status_monitor(argparse.Namespace(interval=2, passive=True)) == 0
    assert len(generations) == 2


@pytest.mark.parametrize("shutdown_mode", ["requested", "interrupted"])
def test_status_monitor_shutdown_cannot_recover_or_promote_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shutdown_mode: Any,
) -> None:
    from zdd import lifecycle

    from agent_worktrees import self_retire, status_monitor_cutover as smc
    from agent_worktrees.worktrees_runtime import WorktreesRuntime

    monkeypatch.setattr(m, "_monitor_lock_path", lambda: tmp_path / "status-monitor.lock")
    monkeypatch.setattr(m, "_aw_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(m, "_load_hook_client_module", lambda: None)
    monkeypatch.setattr(m.locks, "write_lock", lambda _path, extra=None: True)
    elected: list[Any] = [42]
    monkeypatch.setattr(smc, "active_generation_for_pid", lambda pid: elected[0])
    monkeypatch.setattr("agent_worktrees.runtime_monitor_identity.publish_lock", lambda *a, **k: True)
    monkeypatch.setattr(smc, "clear_route_if_owner", lambda pid: False)
    monkeypatch.setattr(self_retire, "is_superseded", lambda *args, **kwargs: False)
    monkeypatch.setattr(m.status_monitor_cli, "sweep_mux_pane_args", lambda: None)
    monkeypatch.setattr(
        m.loop_governance_mod, "LoopGovernance",
        lambda: type("Governance", (), {"recheck": lambda self, checkpoint: {"status": "ready"}})(),
    )
    handles: list[Any] = []
    activations: list[Any] = []
    closed: list[Any] = []
    original_interrupt = KeyboardInterrupt("original monitor interruption")
    record = lifecycle.record

    def interrupt_exit_log(directory: Any, action: Any, **kwargs: Any) -> Any:
        if action == "monitor-exit":
            raise KeyboardInterrupt("diagnostic interruption")
        return record(directory, action, **kwargs)

    monkeypatch.setattr(lifecycle, "record", interrupt_exit_log)
    activate = WorktreesRuntime.activate

    def record_activate(owner: Any) -> Any:
        activations.append(True)
        return activate(owner)

    monkeypatch.setattr(WorktreesRuntime, "activate", record_activate)

    class Control:
        port = 12345

        def __init__(self: Any, handle: Any, **kwargs: Any) -> None:
            handles.append(handle)

        def start(self: Any) -> Any:
            assert handles[0]("promote", {})["adopted"]

        def current_read_count(self: Any, action: Any="worktrees-read") -> Any:
            return int(len(waits) < 2)

        def close(self: Any) -> Any:
            closed.append(True)
            elected[0] = None
            assert handles[0](
                "worktrees-read", {"contract_version": 1, "project": "test"},
            )["ok"] is False
            assert handles[0](
                "repos-map-read", {"repository_map_version": 1, "scope": str(tmp_path.resolve())},
            )["ok"] is False
            assert handles[0]("health", {})["worktrees"]["status"] == "shutdown"
            assert smc._predecessor_health_check("127.0.0.1", 12345) is False

    monkeypatch.setattr(smc, "ControlServer", Control)

    class Client:
        def __init__(self: Any, url: Any) -> None:
            pass

        def health(self: Any) -> Any:
            return handles[0]("health", {})

    monkeypatch.setattr(smc, "ControlClient", Client)
    sweeps: list[Any] = []

    def sweep(*args: Any, **kwargs: Any) -> Any:
        sweeps.append(True)
        repository_map = _repository_map_ready(
            handles[0], {"repository_map_version": 1, "scope": str(tmp_path.resolve())},
        )
        assert repository_map["ok"] and repository_map["inventory_authority"] == "complete"
        assert "repos-map-v1" in handles[0]("health", {})["capabilities"]
        if shutdown_mode == "interrupted":
            return 1
        assert handles[0]("shutdown", {}) == {"shutdown": True}
        elected[0] = None
        assert handles[0]("worktrees-read", {"contract_version": 1, "project": "test"})["ok"] is False
        assert handles[0]("health", {})["worktrees"]["status"] == "shutdown"
        assert smc._predecessor_health_check("127.0.0.1", 12345) is False
        assert handles[0]("promote", {})["adopted"] is False
        assert handles[0]("undrain", {})["draining"] is True
        return 1

    monkeypatch.setattr(m, "_monitor_sweep", sweep)
    waits: list[Any] = []

    def wait(*args: Any, **kwargs: Any) -> Any:
        waits.append(True)
        time.sleep(.01)
        if shutdown_mode == "interrupted":
            raise original_interrupt
        assert handles[0]("health", {})["published"] is False
        assert len(activations) == 2
        assert len(sweeps) == 1
        assert len(waits) <= 2

    monkeypatch.setattr(m.status_monitor_cli, "_wake_interruptible_wait", wait)
    if shutdown_mode == "interrupted":
        with pytest.raises(KeyboardInterrupt) as caught:
            m.cmd_status_monitor(argparse.Namespace(interval=2, passive=True))
        assert caught.value is original_interrupt
        assert closed == [True]
        return
    try:
        assert m.cmd_status_monitor(argparse.Namespace(interval=2, passive=True)) == 0
    except KeyboardInterrupt:
        pytest.fail("diagnostic interruption bypassed mandatory monitor retirement")
    assert closed == [True]
    assert len(waits) == 2
    assert len(activations) == 2


def test_status_monitor_expires_orphaned_pane_args_before_eligible_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_worktrees import sessions_pane_args
    from agent_worktrees import status_monitor_cutover as smc

    monkeypatch.setattr(cfg, "install_dir", lambda: tmp_path)
    root = tmp_path / "pane-args"
    root.mkdir()
    expired = root / "aw-pane-expired.json"
    expired.write_text("orphan")
    os.utime(expired, (0, 0))
    pending = root / "aw-pane-pending.json"
    pending.write_text("pending")
    monkeypatch.setattr(m, "_monitor_lock_path", lambda: tmp_path / "status-monitor.lock")
    monkeypatch.setattr(m, "_load_hook_client_module", lambda: None)
    monkeypatch.setattr(m.locks, "write_lock", lambda _path, extra=None: True)
    monkeypatch.setattr(smc, "publish_route", lambda *a, **k: None)
    _elect_monitor_for_one_iteration(monkeypatch)
    monkeypatch.setattr(smc, "clear_route_if_owner", lambda pid: False)
    runtime_states = iter([False, True])
    monkeypatch.setattr(m, "_runtime_superseded", lambda **_kw: next(runtime_states))
    monkeypatch.setattr(m.status_monitor_cli, "_wake_interruptible_wait", lambda *a, **k: None)

    class _Governance:
        def recheck(self: Any, checkpoint: Any) -> Any:
            return {"status": "ready"}

    monkeypatch.setattr(m.loop_governance_mod, "LoopGovernance", lambda: _Governance())
    events: list[Any] = []
    real_expire = sessions_pane_args.sweep_mux_pane_args

    def expire() -> Any:
        events.append("expire")
        real_expire()

    def sweep(*args: Any, **kwargs: Any) -> Any:
        events.append("sweep")
        assert not expired.exists()
        assert pending.exists()
        return 1

    monkeypatch.setattr(m.status_monitor_cli, "sweep_mux_pane_args", expire)
    monkeypatch.setattr(m, "_monitor_sweep", sweep)
    assert m.cmd_status_monitor(argparse.Namespace(interval=5)) == 0
    assert events == ["expire", "sweep"]


def test_status_monitor_backs_off_at_iteration_boundary_without_mutating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_worktrees import status_monitor_cutover as smc

    lock = tmp_path / "status-monitor.lock"
    monkeypatch.setattr(m, "_monitor_lock_path", lambda: lock)
    monkeypatch.setattr(m, "_load_hook_client_module", lambda: None)
    writes: list[dict[Any, Any] | None] = []
    monkeypatch.setattr(
        m.locks,
        "write_lock",
        lambda _path, extra=None: cast(Callable[..., Any], writes.append)(extra) or True,
    )
    monkeypatch.setattr(smc, "publish_route", lambda *a, **k: None)
    _elect_monitor_for_one_iteration(monkeypatch)
    monkeypatch.setattr(smc, "clear_route_if_owner", lambda pid: False)
    runtime_states = iter([False, True])
    monkeypatch.setattr(m, "_runtime_superseded", lambda **_kw: next(runtime_states))
    monkeypatch.setattr(
        m,
        "_monitor_sweep",
        lambda *args, **kwargs: pytest.fail("sweep must not run while backing off"),
    )
    sleeps: list[float] = []
    monkeypatch.setattr(m.time, "sleep", sleeps.append)
    governance_calls: list[str] = []

    class _Governance:
        def recheck(self: Any, checkpoint: Any) -> Any:
            governance_calls.append(checkpoint)
            return {"status": "backoff", "reason": "maintenance-active"}

    monkeypatch.setattr(
        m.loop_governance_mod,
        "LoopGovernance",
        lambda: _Governance(),
    )

    assert m.cmd_status_monitor(argparse.Namespace(interval=5)) == 0
    assert governance_calls == ["iteration-boundary"]
    assert sleeps == [m._GOVERNANCE_BACKOFF_SECONDS]
    assert len(writes) == 2  # startup ownership stamp only; no loop renewal


@pytest.mark.parametrize("kind", [
    "handoffWake", "worktreeChanged", "nativeToolMutation", "native-unadmitted",
    "nativeToolBatchMutation", "batch-unadmitted", "batch-reads",
    "legacy-batch-shell", "legacy-batch-native", "legacy-batch-read",
    "shellToolMutation", "shell-unadmitted", "shell-read",
    "shell-bash-quoted-brace",
    "mixedToolBatchMutation", "mixed-unadmitted", "mixed-reads", "mixed-invalid",
])
def test_handoff_wake_kind_actually_wakes_the_running_monitor_sweep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: Any) -> None:
    """Wiring-level regression: a real ``handoffWake`` request, dialed through
    the actual loopback ``HookIpcServer`` (the same path ``hook_ipc.
    send_best_effort`` uses), must set the REAL ``wake_event`` the sweep loop
    waits on -- not merely satisfy the pure ``_kind_wakes_sweep`` predicate in
    isolation. Exercises ``_decide`` (the resident's real request handler)
    end to end, the same backoff-at-iteration-boundary quick-exit harness
    ``test_status_monitor_binds_and_unbinds_resident_push`` uses, but with a
    hook policy that actually passes ``ready()`` so a real ``HookIpcServer``
    is constructed."""
    from agent_worktrees import hook_ipc
    from agent_worktrees import resident_push
    from agent_worktrees import status_monitor_cutover as smc
    import socket

    original_client = m._load_hook_client_module()

    class _FakeHookClient:
        def _load_sibling(self: Any, name: Any) -> Any:
            if name in {"tool_call_forms.py", "statelessness_guard.py", "anchor_write_guard.py"}:
                return original_client._load_sibling(name)
            return object()  # any non-None stub satisfies ready()'s check

        def _managed_session_admitted(self: Any, payload: Any) -> Any:
            return kind not in {"native-unadmitted", "batch-unadmitted", "shell-unadmitted", "mixed-unadmitted"}

    lock = tmp_path / "status-monitor.lock"
    monkeypatch.setattr(m, "_monitor_lock_path", lambda: lock)
    monkeypatch.setattr(m, "_load_hook_client_module", lambda: _FakeHookClient())
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m.locks, "write_lock", lambda _path, extra=None: True)
    monkeypatch.setattr(smc, "publish_route", lambda *a, **k: None)
    _elect_monitor_for_one_iteration(monkeypatch)
    monkeypatch.setattr(smc, "clear_route_if_owner", lambda pid: False)
    monkeypatch.setattr(m, "_runtime_superseded", lambda **_kw: False)
    monkeypatch.setattr(
        m,
        "_monitor_sweep",
        lambda *args, **kwargs: pytest.fail("sweep must not run while backing off"),
    )
    monkeypatch.setattr(m.time, "sleep", lambda *_a, **_k: None)

    class _Governance:
        def recheck(self: Any, checkpoint: Any) -> Any:
            # Only back off the main loop's own iteration-boundary check --
            # an in-flight hook request's own pre-mutation recheck must
            # still be admitted ("ready"), or the dial below is refused
            # before it ever reaches _resident_hook_decision/_kind_wakes_sweep.
            if checkpoint == "iteration-boundary":
                return {"status": "backoff", "reason": "test-exit"}
            return {"status": "ready"}

    monkeypatch.setattr(m.loop_governance_mod, "LoopGovernance", lambda: _Governance())

    bound: list[Any] = []
    real_bind = resident_push.bind

    def _spy_bind(wake_event: Any, segment_cache: Any, **kwargs: Any) -> Any:
        bound.append((wake_event, segment_cache))
        real_bind(wake_event, segment_cache, **kwargs)

    monkeypatch.setattr(resident_push, "bind", _spy_bind)

    dial_results: list[Any] = []
    wake_at_reply: list[Any] = []
    start_errors: list[Any] = []

    class _DialingServer(hook_ipc.HookIpcServer):
        handler_settled = threading.Event()

        def _on_request_finished(self: Any) -> None:
            super()._on_request_finished()
            self.handler_settled.set()

        def start(self: Any) -> None:
            try:
                self._start_and_dial()
            except Exception as error:
                start_errors.append(repr(error))
                raise

        def _start_and_dial(self: Any) -> None:
            # Dial AFTER the real (single) start() production calls --
            # production's own _start_request_surfaces() does
            # `HookIpcServer(_decide); hook_server.start()`, so dialing
            # from __init__ would leave this server double-started (the
            # second start() raising, silently discarding hook_server via
            # the production startup guard) while the test still happened
            # to pass because the dial ran before that failure.
            super().start()
            endpoint_lock = tmp_path / "dial-endpoint.json"
            endpoint_lock.write_text(json.dumps(self.rendezvous()), encoding="utf-8")
            wake_event = bound[0][0]
            # Isolate this request from the producer's initial startup wake.
            wake_event.clear()
            before = wake_event.is_set()
            if kind == "handoffWake":
                dial_results.append(hook_ipc.send_best_effort(
                    kind, {"worktree_id": "wt-1"}, lock_path=endpoint_lock,
                ))
            else:
                batch = kind in {"nativeToolBatchMutation", "batch-unadmitted", "batch-reads"}
                payload: dict[Any, Any] = {"toolName": "edit", "cwd": str(tmp_path), "toolArgs": {"path": "one"}}
                if batch:
                    payload = {"cwd": str(tmp_path), "toolCalls": [{
                        "name": "view" if kind == "batch-reads" else "edit",
                        "args": {"path": "one"},
                    }]}
                mixed = kind in {"mixedToolBatchMutation", "mixed-unadmitted", "mixed-reads", "mixed-invalid"}
                if mixed:
                    payload = {"cwd": str(tmp_path), "toolCalls": [
                        {"name": "view", "args": {"path": "one"}},
                        {"name": "powershell", "args": '{"command":"git status"}' if kind == "mixed-reads" else '{"command":"git pull --ff-only"}'},
                    ]}
                    if kind == "mixed-invalid":
                        payload["toolCalls"].append({"name": "unknown"})
                legacy = kind.startswith("legacy-batch-")
                shell = kind in {"shellToolMutation", "shell-unadmitted", "shell-read", "shell-bash-quoted-brace"}
                if shell:
                    payload.update(
                        toolName="powershell",
                        toolArgs=json.dumps({"command": "git --no-pager status" if kind == "shell-read" else "git -c core.quotepath=false pull --ff-only"}),
                    )
                    if kind == "shell-bash-quoted-brace":
                        payload.update(
                            toolName="bash",
                            toolArgs={"command": "echo ${value:-'}'}; git commit -m test"},
                        )
                if legacy:
                    payload.update(toolCalls=[None, {"name": "powershell"}])
                    if kind == "legacy-batch-shell":
                        payload.update(toolName="powershell", toolArgs={"command": "git commit -m test"})
                    elif kind == "legacy-batch-read":
                        payload.update(toolName="view")
                if kind == "worktreeChanged":
                    payload = {"cwd": str(tmp_path)}
                request: dict[Any, Any] = {
                    "version": 1, "token": self.token,
                    "kind": "worktreeChanged" if kind == "worktreeChanged" else "postToolUse" if legacy else "mixedToolBatchMutation" if mixed else "shellToolMutation" if shell else "nativeToolBatchMutation" if batch else "nativeToolMutation",
                    "hook_generation": self.generation, "deadline": time.time() + 1,
                    "payload": payload,
                }
                with socket.create_connection(cast(tuple[str, int], self.server.server_address), timeout=1) as conn:
                    conn.sendall(json.dumps(request).encode() + b"\n")
                    if legacy:
                        dial_results.append(json.loads(conn.makefile("rb").readline())["result"] == {})
                        assert conn.recv(1) == b""
                    else:
                        dial_results.append(conn.recv(1) == b"")
                assert self.handler_settled.wait(1), "request handler did not settle"
                assert self.has_recent_hook_demand() is (
                    kind not in {"native-unadmitted", "batch-unadmitted", "shell-unadmitted", "mixed-unadmitted", "mixed-invalid"}
                )
            wake_at_reply.append((before, wake_event.is_set()))

    monkeypatch.setattr(hook_ipc, "HookIpcServer", _DialingServer)

    assert m.cmd_status_monitor(argparse.Namespace(interval=5)) == 0

    assert not start_errors, start_errors
    assert dial_results == [True], "the real wire round-trip must be accepted"
    assert len(bound) == 1
    # The loop may legitimately consume the event while draining after start().
    assert wake_at_reply == [(False, kind not in {
        "native-unadmitted", "batch-unadmitted", "batch-reads", "legacy-batch-read",
        "shell-unadmitted", "shell-read",
        "mixed-unadmitted", "mixed-reads", "mixed-invalid",
    })], (
        "a real handoffWake request through the actual HookIpcServer must "
        "set the real wake_event the sweep loop waits on, not just satisfy "
        "the _kind_wakes_sweep predicate in isolation"
    )


@pytest.mark.parametrize("phase", ["collection", "serialization"])
@pytest.mark.parametrize("traffic", [
    "pre", "post-read", "batch-read", "mixed-read", "shell-read", "post-write", "shell-unknown",
])
def test_slow_roster_does_not_starve_real_pretool_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: Any, traffic: str,
) -> None:
    import socket

    from agent_worktrees import allocation_link_runtime, hook_ipc, worktrees_producer
    from agent_worktrees import status_monitor_cutover as smc
    from agent_worktrees.worktrees_runtime import WorktreesRuntime

    original_client = m._load_hook_client_module()

    class Client:
        def _load_sibling(self: Any, name: Any) -> Any:
            if name in {"tool_call_forms.py", "statelessness_guard.py", "anchor_write_guard.py"}:
                return original_client._load_sibling(name)
            return object()

        def _managed_session_admitted(self: Any, _payload: Any) -> Any:
            return True

    monkeypatch.setattr(m, "_monitor_lock_path", lambda: tmp_path / "status-monitor.lock")
    monkeypatch.setattr(m, "_load_hook_client_module", Client)
    monkeypatch.setattr(m.locks, "write_lock", lambda _path, extra=None: True)
    monkeypatch.setattr(smc, "publish_route", lambda *a, **k: None)
    _elect_monitor_for_one_iteration(monkeypatch)
    monkeypatch.setattr(smc, "clear_route_if_owner", lambda pid: False)
    monkeypatch.setattr(m, "_runtime_superseded", lambda **kw: False)
    monkeypatch.setattr(m, "_monitor_sweep", lambda *a, **k: pytest.fail("unexpected sweep"))
    monkeypatch.setattr(m.time, "sleep", lambda *a: None)

    class Governance:
        def recheck(self: Any, checkpoint: Any) -> Any:
            return {"status": "backoff" if checkpoint == "iteration-boundary" else "ready"}

    monkeypatch.setattr(m.loop_governance_mod, "LoopGovernance", Governance)
    locks, replies, errors, projects, runtimes = [], [], [], [], []
    real_linker = allocation_link_runtime.AllocationLinkRuntime
    for_monitor = WorktreesRuntime.for_monitor

    def runtime(*args: Any, **kwargs: Any) -> Any:
        owner = for_monitor(*args, **kwargs)
        runtimes.append(owner)
        return owner

    monkeypatch.setattr(WorktreesRuntime, "for_monitor", runtime)

    def linker(*args: Any, **kwargs: Any) -> Any:
        locks.append(kwargs["context_lock"])
        return real_linker(*args, **kwargs)

    monkeypatch.setattr(allocation_link_runtime, "AllocationLinkRuntime", linker)
    entered, release = threading.Event(), threading.Event()

    def stall() -> Any:
        entered.set()
        assert release.wait(2), "policy request did not release roster collection"
        projects.append(m.cfg.project_name())

    def collect(*args: Any) -> Any:
        if phase == "collection":
            stall()
        return []

    def materialize(*args: Any, **kwargs: Any) -> Any:
        if phase == "serialization":
            stall()
        return []

    monkeypatch.setattr(m.tracking, "list_records", collect)
    monkeypatch.setattr(worktrees_producer, "materialize", materialize)
    monkeypatch.setattr(m.sessions, "scan_sessions_fast", lambda _: m.sessions.SessionContext())
    monkeypatch.setattr(m.sessions, "mux_status_many", lambda _: {})
    monkeypatch.setattr(m.reclaim, "bare_orphan_worktree_ids", lambda: set())
    monkeypatch.setattr(m.reclaim, "live_bridge_worktrees", lambda: set())
    monkeypatch.setattr(m, "_classify_records_live", lambda *a, **k: {})
    config_path = m.cfg.project_dir("roster-project") / "config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps({
        "repos": {"roster-project": {"anchor": str(tmp_path), "default_branch": "main"}},
    }))

    def policy(*args: Any, **kwargs: Any) -> Any:
        m.cfg.set_active_project("hook-project")
        return {"permissionDecision": "deny", "permissionDecisionReason": "fixture guard"}

    monkeypatch.setattr(m, "_resident_hook_decision", policy)

    class Server(hook_ipc.HookIpcServer):
        handler_settled = threading.Event()

        def _on_request_finished(self: Any) -> None:
            super()._on_request_finished()
            self.handler_settled.set()

        def start(self: Any) -> Any:
            try:
                self._start_and_probe()
            except Exception as error:
                errors.append(error)
                raise

        def _start_and_probe(self: Any) -> None:
            super().start()
            owner = runtimes[0]
            owner.publish("roster-project", [{"id": "prior"}], observed_at=1.0)
            refreshed = owner._refreshed["roster-project"]
            invalidates = traffic in {"post-write", "shell-unknown"}
            native = traffic in {"batch-read", "mixed-read", "shell-read", "shell-unknown"}
            kind = {
                "pre": "preToolUse", "post-read": "postToolUse", "post-write": "postToolUse",
                "batch-read": "nativeToolBatchMutation", "mixed-read": "mixedToolBatchMutation",
                "shell-read": "shellToolMutation", "shell-unknown": "shellToolMutation",
            }[traffic]
            payload: dict[str, Any] = {"cwd": str(tmp_path), "toolName": "view"}
            if traffic == "post-write":
                payload.update(toolName="edit", toolArgs={"path": "one"})
            elif traffic in {"batch-read", "mixed-read"}:
                payload["toolCalls"] = [{"name": "view", "args": {"path": "one"}}]
                if traffic == "mixed-read":
                    payload["toolCalls"].append({
                        "name": "powershell", "args": {"command": "git status"},
                    })
            elif traffic in {"shell-read", "shell-unknown"}:
                payload.update(
                    toolName="powershell",
                    toolArgs={"command": "git status"} if traffic == "shell-read" else {},
                )

            def observe() -> Any:
                try:
                    worktrees_producer.publish_project_rosters(
                        ["roster-project"], interval=5, project_lock=locks[0],
                        lifecycle_priority=None, governance=None, segment_cache=None,
                        config_cache_for_project=None, warm_list_cache=lambda **kw: None,
                        roster_publisher=lambda: worktrees_producer.publish_active_project(
                            owner, publication_lock=locks[0],
                        ),
                    )
                except Exception as error:
                    errors.append(error)

            worker = threading.Thread(target=observe)
            worker.start()
            try:
                assert entered.wait(2), "roster did not reach the held phase"
                with socket.create_connection(cast(tuple[str, int], self.server.server_address), timeout=1) as conn:
                    conn.sendall(json.dumps({
                        "version": 1, "token": self.token, "kind": kind,
                        "hook_generation": self.generation,
                        "payload": payload, "deadline": time.time() + 0.5,
                    }).encode() + b"\n")
                    if native:
                        assert conn.recv(1) == b""
                    else:
                        with conn.makefile("rb") as stream:
                            replies.append(json.loads(stream.readline(65536)))
                assert self.handler_settled.wait(1), "hook handler did not settle"
            finally:
                release.set()
                worker.join(2)
                assert not worker.is_alive(), "roster worker did not settle"
                rows = owner.store.read("roster-project")["worktrees"]
                assert [row["id"] for row in rows] == []
                assert "roster-project" not in owner._publication_errors
                followup = owner.take_changed_projects(lambda _p: None)
                if invalidates:
                    assert owner._refreshed["roster-project"] >= refreshed
                    assert "roster-project" in followup
                else:
                    assert "roster-project" not in followup

    monkeypatch.setattr(hook_ipc, "HookIpcServer", Server)
    assert m.cmd_status_monitor(argparse.Namespace(interval=5)) == 0
    assert not errors
    assert projects == ["roster-project"]
    if traffic in {"pre", "post-read", "post-write"}:
        assert len(replies) == 1
        assert replies[0]["result"]["permissionDecision"] == "deny"
        assert "fallback" not in replies[0]
    else:
        assert replies == []


@pytest.mark.parametrize("failure", ["deadline", "lifecycle", "busy", "runway"])
def test_policy_admission_preserves_specific_refusal_and_lock_custody(failure: Any) -> None:
    from agent_worktrees.hook_ipc import HookUnavailable
    from agent_worktrees.resident_hook_admission import acquire_policy_lock

    lock, priority = threading.Lock(), threading.Event()
    if failure == "busy":
        lock.acquire()
    if failure == "lifecycle":
        priority.set()
    expected: dict[Any, Any] = {
        "deadline": "deadline-expired", "lifecycle": "lifecycle-priority",
        "busy": "state-lock-busy", "runway": "lifecycle-runway",
    }
    try:
        with pytest.raises(HookUnavailable) as caught:
            acquire_policy_lock(
                "sessionStart" if failure == "runway" else "preToolUse",
                time.time() + (-1 if failure == "deadline" else 0.5),
                lock, priority, 1.0,
                timeout=m._resident_hook_lock_timeout, should_yield=m._resident_hook_should_yield,
            )
        assert caught.value.reason == expected[failure]
        assert lock.locked() is (failure == "busy")
    finally:
        if lock.locked():
            lock.release()


@pytest.mark.parametrize("invalidated", [False, True])
def test_fresh_snapshot_survives_busy_mutation_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalidated: Any) -> None:
    import socket

    from agent_worktrees import allocation_link_runtime, hook_ipc, resident_push
    from agent_worktrees import status_monitor_cutover as smc

    class Client:
        def _load_sibling(self: Any, _name: Any) -> Any:
            return object()

    monkeypatch.setattr(m, "_monitor_lock_path", lambda: tmp_path / "status-monitor.lock")
    monkeypatch.setattr(m, "_load_hook_client_module", lambda: Client())
    monkeypatch.setattr(m.git_ops, "_windows_observation", lambda: True)
    monkeypatch.setattr(m.locks, "write_lock", lambda _path, extra=None: True)
    monkeypatch.setattr(smc, "publish_route", lambda *a, **k: None)
    _elect_monitor_for_one_iteration(monkeypatch)
    monkeypatch.setattr(smc, "clear_route_if_owner", lambda pid: False)
    monkeypatch.setattr(m, "_runtime_superseded", lambda **kw: False)
    monkeypatch.setattr(m, "_monitor_sweep", lambda *a, **k: pytest.fail("unexpected sweep"))
    monkeypatch.setattr(m.time, "sleep", lambda *a: None)

    class Governance:
        def recheck(self: Any, checkpoint: Any) -> Any:
            return {"status": "backoff" if checkpoint == "iteration-boundary" else "ready"}

    monkeypatch.setattr(m.loop_governance_mod, "LoopGovernance", Governance)
    locks, caches, replies = [], [], []
    real_linker = allocation_link_runtime.AllocationLinkRuntime
    real_bind = resident_push.bind

    def linker(*args: Any, **kwargs: Any) -> Any:
        locks.append(kwargs["context_lock"])
        return real_linker(*args, **kwargs)

    def bind(wake: Any, cache: Any, **kwargs: Any) -> Any:
        caches.append(cache)
        real_bind(wake, cache, **kwargs)

    monkeypatch.setattr(allocation_link_runtime, "AllocationLinkRuntime", linker)
    monkeypatch.setattr(resident_push, "bind", bind)
    path = str(tmp_path / "worktree")

    class Server(hook_ipc.HookIpcServer):
        def start(self: Any) -> Any:
            super().start()
            cache = caches[0]
            key = cache._key(path)
            original = (time.monotonic(), "last completed status")
            cache._entries[key] = original
            cache._entry_projects[key] = "A"
            ticket = cache.begin_observation("A", str(tmp_path), str(tmp_path / "other"))
            if invalidated:
                cache.invalidate(path)
            try:
                with locks[0], socket.create_connection(cast(tuple[str, int], self.server.server_address), timeout=2) as conn:
                    request: dict[Any, Any] = {
                        "version": 1, "token": self.token, "kind": "snapshot",
                        "payload": {"cwd": path}, "deadline": time.time() + 2,
                    }
                    conn.sendall(json.dumps(request).encode() + b"\n")
                    with conn.makefile("rb") as stream:
                        replies.append(json.loads(stream.readline(65536)))
                assert cache._entries[key] == original
                assert cache.observation_counts() == (1, 0)
            finally:
                cache.finish_observation(ticket)

    monkeypatch.setattr(hook_ipc, "HookIpcServer", Server)
    assert m.cmd_status_monitor(argparse.Namespace(interval=5)) == 0
    assert len(replies) == 1
    if invalidated:
        assert replies[0]["fallback"] is True
    else:
        assert replies[0]["result"] == {"segment": "last completed status"}
        assert "fallback" not in replies[0]


def test_status_monitor_binds_and_unbinds_resident_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """resident_push must be bound to THIS run's real wake-event/segment-cache
    at startup (so a `status_disposition_write` verb served in-process during
    this monitor's lifetime can push an immediate refresh instead of waiting
    out `interval` -- see resident_push.py/test_resident_push.py) and
    explicitly un-bound again on shutdown, isolated via the same
    single-iteration governance-backoff exit `test_status_monitor_backs_off_
    at_iteration_boundary_without_mutating` uses."""
    from agent_worktrees import resident_push
    from agent_worktrees import status_monitor_cutover as smc

    lock = tmp_path / "status-monitor.lock"
    monkeypatch.setattr(m, "_monitor_lock_path", lambda: lock)
    monkeypatch.setattr(m, "_load_hook_client_module", lambda: None)
    monkeypatch.setattr(m.locks, "write_lock", lambda _path, extra=None: True)
    monkeypatch.setattr(smc, "publish_route", lambda *a, **k: None)
    _elect_monitor_for_one_iteration(monkeypatch)
    monkeypatch.setattr(smc, "clear_route_if_owner", lambda pid: False)
    runtime_states = iter([False, True])
    monkeypatch.setattr(m, "_runtime_superseded", lambda **_kw: next(runtime_states))
    monkeypatch.setattr(
        m,
        "_monitor_sweep",
        lambda *args, **kwargs: pytest.fail("sweep must not run while backing off"),
    )
    monkeypatch.setattr(m.time, "sleep", lambda *_a, **_k: None)

    class _Governance:
        def recheck(self: Any, checkpoint: Any) -> Any:
            return {"status": "backoff", "reason": "test-exit"}

    monkeypatch.setattr(m.loop_governance_mod, "LoopGovernance", lambda: _Governance())

    bound: list[Any] = []
    real_bind = resident_push.bind

    def _spy_bind(wake_event: Any, segment_cache: Any, **kwargs: Any) -> Any:
        bound.append((wake_event, segment_cache))
        real_bind(wake_event, segment_cache, **kwargs)

    monkeypatch.setattr(resident_push, "bind", _spy_bind)
    reset_calls: list[Any] = []
    real_reset = resident_push.reset

    def _spy_reset() -> Any:
        reset_calls.append(True)
        real_reset()

    monkeypatch.setattr(resident_push, "reset", _spy_reset)

    assert m.cmd_status_monitor(argparse.Namespace(interval=5)) == 0

    assert len(bound) == 1
    wake_event, segment_cache = bound[0]
    assert isinstance(wake_event, threading.Event)
    assert hasattr(segment_cache, "invalidate")  # the real _StatusSegmentCache
    assert reset_calls == [True]
    # Un-bound at shutdown -- a stray notify() after this monitor exits must
    # be a safe no-op, never touch a wake-event/cache from a dead run.
    assert resident_push._wake_event is None
    assert resident_push._segment_cache is None


def test_classify_daemon_started_published_in_lock_and_closed_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 4d (#2323): the resident monitor must actually start the
    classify-coalescing server, publish its rendezvous fields into the SAME
    lock write as the hook server's own fields, and close it on exit -- a
    regression here would silently force every ``list --json --classify``
    caller onto the (still-correct, but un-accelerated) lease-guarded path.
    Exercises the real `cmd_status_monitor` startup/shutdown path (mirrors
    `test_status_monitor_backs_off_at_iteration_boundary_without_mutating`'s
    isolation technique -- an immediate governance backoff that exits the
    loop after exactly one iteration) with a REAL `classify_daemon` server,
    never this host's own real resident monitor or lock file.
    """
    from agent_worktrees import status_monitor_cutover as smc

    lock = tmp_path / "status-monitor.lock"
    monkeypatch.setattr(m, "_monitor_lock_path", lambda: lock)
    monkeypatch.setattr(m, "_load_hook_client_module", lambda: None)
    writes: list[dict[Any, Any] | None] = []
    monkeypatch.setattr(
        m.locks,
        "write_lock",
        lambda _path, extra=None: cast(Callable[..., Any], writes.append)(extra) or True,
    )
    monkeypatch.setattr(smc, "publish_route", lambda *a, **k: None)
    _elect_monitor_for_one_iteration(monkeypatch)
    monkeypatch.setattr(smc, "clear_route_if_owner", lambda pid: False)
    runtime_states = iter([False, True])
    monkeypatch.setattr(m, "_runtime_superseded", lambda **_kw: next(runtime_states))
    monkeypatch.setattr(
        m,
        "_monitor_sweep",
        lambda *args, **kwargs: pytest.fail("sweep must not run in this test"),
    )
    sleeps: list[float] = []
    monkeypatch.setattr(m.time, "sleep", sleeps.append)

    class _Governance:
        def recheck(self: Any, checkpoint: Any) -> Any:
            return {"status": "backoff", "reason": "test-exit"}

    monkeypatch.setattr(m.loop_governance_mod, "LoopGovernance", lambda: _Governance())


    closed: dict[Any, Any] = {"n": 0}
    real_close = CoalescingServer.close

    def _spy_close(self: Any) -> Any:
        closed["n"] += 1
        real_close(self)

    monkeypatch.setattr(CoalescingServer, "close", _spy_close)

    assert m.cmd_status_monitor(argparse.Namespace(interval=5)) == 0

    assert len(writes) == 2  # early ownership stamp, then the servers-included stamp
    early_stamp, servers_stamp = writes
    # The very first write is the bare single-active ownership claim, made
    # before either server exists -- it never carries rendezvous fields.
    assert isinstance(early_stamp, dict)
    assert "classify_endpoint" not in early_stamp
    assert "hook_endpoint" not in early_stamp
    assert "checkout_relocation_writer_generation" not in early_stamp
    assert isinstance(servers_stamp, dict)
    assert "classify_endpoint" in servers_stamp
    assert "classify_token" in servers_stamp
    assert "classify_generation" in servers_stamp
    # Never collides with the hook server's own namespace.
    assert "hook_endpoint" not in servers_stamp
    assert "worktree_status_endpoint" in servers_stamp
    assert "worktree_status_token" in servers_stamp
    assert "worktree_status_generation" in servers_stamp
    assert "managed_mux_endpoint" in servers_stamp
    assert "managed_mux_token" in servers_stamp
    assert "managed_mux_generation" in servers_stamp
    assert "tracking_write_endpoint" in servers_stamp
    assert "tracking_write_token" in servers_stamp
    assert "tracking_write_generation" in servers_stamp
    assert servers_stamp["checkout_relocation_writer_generation"] == 1
    assert closed["n"] == 4  # classify_server + worktree_status_server + managed_mux_server + tracking_write_server


def test_self_retire_softly_closes_admission_before_hard_closing_on_final_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The single-shot-caller admission-discipline contract, wired end to
    end through the real resident monitor: once this daemon observes itself
    superseded (``self_retire.is_superseded``), ``_enter_drain_only_state``
    must soft-close each live request surface (``CoalescingServer.
    close_admission`` -- socket stays open, new callers get a structured
    rejection) rather than immediately hard-closing it. The hard ``close()``
    that actually tears the socket down remains reserved for the real final
    exit in this function's own ``finally`` block, once the bounded
    self-retire confirmation count is reached. A regression that reverts to
    hard-closing immediately on the first superseded observation would make
    ``close()`` fire before the loop's own break -- this test pins the
    ordering, not just the call count.
    """
    from agent_worktrees import classify_daemon, self_retire
    from agent_worktrees import status_monitor_cutover as smc

    lock = tmp_path / "status-monitor.lock"
    monkeypatch.setattr(m, "_monitor_lock_path", lambda: lock)
    monkeypatch.setattr(m, "_load_hook_client_module", lambda: None)
    monkeypatch.setattr(m.locks, "write_lock", lambda _path, extra=None: True)
    monkeypatch.setattr(smc, "publish_route", lambda *a, **k: None)
    monkeypatch.setattr(smc, "clear_route_if_owner", lambda pid: False)
    # A fixed, non-None generation makes `self_retire_generation` non-None
    # from the very first iteration, so the self-retire branch (not the
    # unrelated `runtime_superseded()` early-exit) drives this test.
    monkeypatch.setattr(smc, "active_generation_for_pid", lambda pid: 42)
    monkeypatch.setattr(self_retire, "is_superseded", lambda *a, **k: True)
    monkeypatch.setattr(
        m,
        "_monitor_sweep",
        lambda *args, **kwargs: pytest.fail("sweep must not run once admission is closed"),
    )
    # Skip the real interval wait between iterations -- this test only
    # needs the bounded (2-confirmation) self-retire loop to run its
    # course quickly, not to exercise real wake/backstop timing.
    monkeypatch.setattr(m.status_monitor_cli, "_wake_interruptible_wait", lambda *a, **k: None)

    events: list[tuple[str, str]] = []
    classify_servers: list[Any] = []
    closed_servers: list[Any] = []
    real_start = classify_daemon.start_server
    real_close_admission = CoalescingServer.close_admission
    real_close = CoalescingServer.close

    def _record_start(*args: Any, **kwargs: Any) -> Any:
        server = real_start(*args, **kwargs)
        classify_servers.append(server)
        return server

    def _spy_close_admission(self: Any, reason: Any="superseded") -> Any:
        if self in classify_servers:
            events.append(("close_admission", reason))
        real_close_admission(self, reason)

    def _spy_close(self: Any) -> Any:
        closed_servers.append(self)
        if self in classify_servers:
            events.append(("close", ""))
        real_close(self)

    monkeypatch.setattr(classify_daemon, "start_server", _record_start)
    monkeypatch.setattr(CoalescingServer, "close_admission", _spy_close_admission)
    monkeypatch.setattr(CoalescingServer, "close", _spy_close)

    assert m.cmd_status_monitor(argparse.Namespace(interval=2)) == 0

    kinds = [kind for kind, _ in events]
    # Soft-close (admission rejection, socket stays open) happens at least
    # once per confirmation iteration, strictly before any hard close.
    assert kinds.count("close_admission") >= 1
    assert kinds.index("close_admission") < kinds.index("close")
    assert all(reason == "superseded" for kind, reason in events if kind == "close_admission")
    # The hard close at real exit covers every live request surface exactly
    # once each (classify_server + worktree_status_server + managed_mux_server
    # + tracking_write_server), same invariant as the sibling test above --
    # soft-closing never skips the eventual real teardown.
    assert len(closed_servers) == len(set(closed_servers)) == 4


def test_sweep_rechecks_before_publish_and_retains_registered_session_on_generation_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(m.git_ops, "_windows_observation", lambda: False)
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_monitor_maybe_trigger_handoff_cutover", lambda *_a: None)
    mux_calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        m,
        "_monitor_mux_set",
        lambda mux_bin, sess, opt, val: cast(Callable[..., Any], mux_calls.append)((sess, opt, val)) or True,
    )
    segment_cache = type("Cache", (), {"get": staticmethod(lambda _path: "SEG")})()
    governance_calls: list[str] = []

    class _Governance:
        def recheck(self: Any, checkpoint: Any) -> Any:
            governance_calls.append(checkpoint)
            return {"status": "revalidation-required", "reason": "generation-changed"}

    with pytest.raises(m._StatusMonitorGovernanceDeferred):
        m._monitor_sweep(
            "tmux",
            "T",
            "P",
            set(),
            segment_cache=segment_cache,
            governance=_Governance(),
        )

    assert governance_calls == ["pre-mutation:publish-status"]
    assert (reg / "wt-a").exists()
    assert mux_calls == []


def test_sweep_rechecks_before_render_status_and_retains_registered_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_monitor_maybe_trigger_handoff_cutover", lambda *_a: None)
    monkeypatch.setattr(
        m,
        "_monitor_mux_set",
        lambda *args, **kwargs: pytest.fail("mux publish must not run after render guard"),
    )
    governance_calls: list[str] = []

    class _Governance:
        def recheck(self: Any, checkpoint: Any) -> Any:
            governance_calls.append(checkpoint)
            return {"status": "revalidation-required", "reason": "generation-changed"}

    with pytest.raises(m._StatusMonitorGovernanceDeferred):
        m._monitor_sweep(
            "tmux",
            "T",
            "P",
            set(),
            governance=_Governance(),
        )

    assert governance_calls == ["pre-mutation:render-status"]
    assert (reg / "wt-a").exists()


def test_sweep_proceeds_when_iteration_and_pre_mutation_checks_stay_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = tmp_path / "reg"
    monkeypatch.setattr(m, "_monitor_registry_dir", lambda: reg)
    m._register_session_for_monitor("wt-a", "/w/a", session_incarnation="$1:100")
    monkeypatch.setattr(m, "_monitor_list_sessions", lambda mux_bin: {"wt-a": (1, "$1:100")})
    monkeypatch.setattr(m, "_activate_project_for_path", lambda *a, **k: None)
    monkeypatch.setattr(m, "_render_status_context", lambda *a, **k: "CTX")
    monkeypatch.setattr(m, "_render_status_segment", lambda *a, **k: "SEG")
    monkeypatch.setattr(m, "_monitor_maybe_trigger_handoff_cutover", lambda *_a: None)
    monkeypatch.setattr(m, "_warm_list_cache_for_active_project", lambda **kw: 0)
    mux_calls = _capture_set(monkeypatch)
    governance_calls: list[str] = []

    class _Governance:
        def recheck(self: Any, checkpoint: Any) -> Any:
            governance_calls.append(checkpoint)
            return {"status": "ready", "reason": "current", "baseline": {}}

    ctx_done: set[str] = set()
    assert (
        m._monitor_sweep(
            "tmux",
            "T",
            "P",
            ctx_done,
            governance=_Governance(),
        )
        == 1
    )
    assert "wt-a" in ctx_done
    assert ("wt-a", "@aw_seg", "SEG") in mux_calls
    assert "pre-mutation:publish-status" in governance_calls


# --- windowless daemon spawn (the "headed status-monitor" DefTerm bug) --------


def test_windowless_python_prefers_pythonw_on_windows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        agent_procutil,
        "os",
        types.SimpleNamespace(**{**vars(os), "name": "nt"}),
    )
    (tmp_path / "python.exe").write_text("")
    pyw = tmp_path / "pythonw.exe"
    pyw.write_text("")
    monkeypatch.setattr(m.sys, "executable", str(tmp_path / "python.exe"))
    assert m._windowless_python() == str(pyw)


def test_windowless_python_falls_back_without_pythonw(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        agent_procutil,
        "os",
        types.SimpleNamespace(**{**vars(os), "name": "nt"}),
    )
    py = tmp_path / "python.exe"
    py.write_text("")
    monkeypatch.setattr(m.sys, "executable", str(py))
    assert m._windowless_python() == str(py)  # no pythonw sibling -> fall back


def test_windowless_python_noop_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        agent_procutil,
        "os",
        types.SimpleNamespace(**{**vars(os), "name": "posix"}),
    )
    monkeypatch.setattr(m.sys, "executable", "/usr/bin/python3")
    assert m._windowless_python() == "/usr/bin/python3"


def test_spawn_detached_uses_console_python_windowless_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees.status_monitor_python import direct_monitor_python

    seen: dict[Any, Any] = {}

    def _fake_popen(argv: Any, **kwargs: Any) -> Any:
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        seen["env"] = kwargs["env"]
        return object()

    monkeypatch.setenv("GH_TOKEN", "secret")
    monkeypatch.setenv("GITHUB_TOKEN", "other-secret")
    monkeypatch.setenv("AGENT_WORKTREES_AHP_AUTH_TOKEN", "handoff-secret")
    monkeypatch.setenv("SAFE_VALUE", "kept")
    from agent_worktrees import status_monitor_cutover as smc

    monkeypatch.setattr(smc, "spawn_daemon", _fake_popen)
    assert m._spawn_detached([m.sys.executable, "-m", "agent_worktrees", "status-monitor"]) is True
    expected_python, expected_env = direct_monitor_python(m.sys.executable)
    assert seen["argv"][0] == expected_python
    assert all(seen["env"][key] == value for key, value in expected_env.items())
    assert seen["argv"][1:] == ["-B", "-m", "agent_worktrees", "status-monitor"]
    # Windows: periodic console children inherit one hidden console tree.
    assert seen["kwargs"]["console_children"] is True
    assert seen["env"]["SAFE_VALUE"] == "kept"
    assert "GH_TOKEN" not in seen["env"]
    assert "GITHUB_TOKEN" not in seen["env"]
    assert "AGENT_WORKTREES_AHP_AUTH_TOKEN" not in seen["env"]


def test_spawn_detached_scrubs_session_id_and_roots_cwd_at_install_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A resident, host-wide daemon must not inherit the ephemeral session
    id or cwd of whichever CLI invocation happened to ensure it -- it
    outlives all of them. Its cwd is the stable install root
    (marketplace-cell root, or legacy ``~/.agent-worktrees``), not a
    version slot that churns on every update.

    ``COPILOT_EXTENSIONS_CONTEXT``/``COPILOT_PLUGIN_ROOT`` must survive
    unchanged (Copilot review finding on PR #3906): the daemon itself calls
    ``cfg.install_dir()`` throughout its own lifetime, and
    ``registry_paths.registry_root()`` treats an absent context as legacy
    mode -- stripping it would make a cell-spawned daemon resolve its OWN
    monitor lock/state under the legacy root instead of its cell's, even
    though its cwd was correctly cell-rooted at spawn time."""
    seen: dict[Any, Any] = {}

    def _fake_popen(argv: Any, **kwargs: Any) -> Any:
        seen["kwargs"] = kwargs
        return object()

    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "some-cell")
    monkeypatch.setenv("COPILOT_PLUGIN_ROOT", "/some/installed-plugin/path")
    monkeypatch.setenv("copilot_agent_session_id", "mixed-case-should-also-be-scrubbed")
    monkeypatch.setenv("SAFE_VALUE", "kept")
    from agent_worktrees import status_monitor_cutover as smc

    monkeypatch.setattr(smc, "spawn_daemon", _fake_popen)

    install_root = tmp_path / "cell-root"
    install_root.mkdir(parents=True)
    monkeypatch.setattr(m.cfg, "install_dir", lambda: install_root)

    assert m._spawn_detached([m.sys.executable, "-m", "agent_worktrees", "status-monitor"]) is True
    env = seen["kwargs"]["env"]
    assert env["COPILOT_EXTENSIONS_CONTEXT"] == "some-cell"
    assert env["COPILOT_PLUGIN_ROOT"] == "/some/installed-plugin/path"
    assert "COPILOT_AGENT_SESSION_ID" not in env
    assert "copilot_agent_session_id" not in env
    assert env["SAFE_VALUE"] == "kept"
    assert seen["kwargs"]["cwd"] == str(install_root)


def test_daemon_cwd_degrades_to_home_when_install_dir_is_unresolved(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import status_monitor_runtime as smr

    monkeypatch.setattr(m.cfg, "install_dir", lambda: (_ for _ in ()).throw(Exception("boom")))
    assert smr._daemon_cwd() == os.path.expanduser("~")


def test_daemon_cwd_degrades_to_home_when_install_dir_does_not_exist(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from agent_worktrees import status_monitor_runtime as smr

    missing = tmp_path / "not-installed"
    monkeypatch.setattr(m.cfg, "install_dir", lambda: missing)
    assert smr._daemon_cwd() == os.path.expanduser("~")


@pytest.mark.parametrize("path", ["resident", "passive"])
def test_relative_agent_home_launches_from_the_callers_absolute_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, path: Any) -> None:
    """``spawn_daemon`` rejects a relative cwd, and the child re-reads
    ``AGENT_HOME`` from that cwd: both must name the caller's state root."""
    from agent_worktrees import status_monitor_cutover as smc

    seen: dict[Any, Any] = {}

    def _fake_spawn(argv: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return object()

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setenv("AGENT_HOME", "state")
    (tmp_path / "state" / ".agent-worktrees").mkdir(parents=True)
    monkeypatch.setattr(smc, "spawn_daemon", _fake_spawn)
    if path == "resident":
        assert m._spawn_detached([m.sys.executable, "-m", "agent_worktrees", "status-monitor"])
    else:
        smc.spawn_passive(m.sys.executable, port=1)
    assert seen["cwd"] == str(tmp_path / "state" / ".agent-worktrees")
    assert seen["env"]["AGENT_HOME"] == str(tmp_path / "state")


def test_headless_child_guard_ors_no_window() -> None:
    from conftest import _headless_creationflags

    assert _headless_creationflags(0) & 0x08000000


def test_headless_child_guard_respects_explicit_new_console() -> None:
    from conftest import _headless_creationflags

    flags = _headless_creationflags(0x00000010)
    assert not (flags & 0x08000000)
    assert flags & 0x00000010


class TestWaitForTrackingWriteIdle:
    """2026-09-26 PR review round 4: the tracking_write server must not be
    closed while a write is still executing, on *any* shutdown path (not
    just the empty-strike idle-exit branch) -- extracted as its own
    function specifically so this deadline/poll logic is directly
    unit-testable without driving the full cmd_status_monitor lifecycle.
    """

    def test_returns_immediately_when_never_busy(self: Any) -> None:
        from agent_worktrees import status_monitor_cli

        sleeps: list[Any] = []
        status_monitor_cli._wait_for_tracking_write_idle(
            lambda: False,
            now=lambda: 100.0,
            sleep=sleeps.append,
        )
        assert sleeps == []

    def test_polls_until_busy_clears(self: Any) -> None:
        from agent_worktrees import status_monitor_cli

        busy_calls: dict[Any, Any] = {"n": 0}

        def _busy() -> Any:
            busy_calls["n"] += 1
            return busy_calls["n"] < 3

        sleeps: list[Any] = []
        status_monitor_cli._wait_for_tracking_write_idle(
            _busy,
            grace_s=10.0,
            poll_interval_s=0.1,
            now=lambda: 100.0,  # deadline never reached at this fixed time
            sleep=sleeps.append,
        )
        assert busy_calls["n"] == 3
        assert sleeps == [0.1, 0.1]

    def test_gives_up_at_the_grace_deadline_even_if_still_busy(self: Any) -> None:
        from agent_worktrees import status_monitor_cli

        clock: dict[Any, Any] = {"t": 100.0}

        def _now() -> Any:
            return clock["t"]

        def _sleep(interval: Any) -> Any:
            clock["t"] += interval

        status_monitor_cli._wait_for_tracking_write_idle(
            lambda: True,  # never clears on its own
            grace_s=0.25,
            poll_interval_s=0.1,
            now=_now,
            sleep=_sleep,
        )
        # Gave up once the deadline passed -- never spun forever on a
        # permanently-busy/wedged compute.
        assert clock["t"] >= 100.25


def test_health_reports_process_memory_from_proc_status(tmp_path: Path) -> None:
    from agent_worktrees.status_monitor_health import process_memory

    status = tmp_path / "status"
    status.write_text("Name:\tpython\nVmHWM:\t    2048 kB\nVmRSS:\t    1024 kB\n")
    assert process_memory(status) == {"rss_bytes": 1024 * 1024, "peak_rss_bytes": 2048 * 1024}
