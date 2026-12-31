"""Live-mapping backstop cadence and periodic session verification."""

from __future__ import annotations

import importlib
import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from agent_remote_driver.mux_observation_types import Observation
from work_coalescing_singleton import CoalescingServer

from worktree_manager import mux_attached_clients
from worktree_manager import mux_daemon
from worktree_manager import mux_daemon_live
from worktree_manager import mux_discovery
from worktree_manager import mux_mapping_registry
from worktree_manager import restart_observer

ROOT = Path(__file__).resolve().parents[2]
_AGENT_WORKTREES_SRC = ROOT / "plugins" / "agent-worktrees" / "src"

# agent-worktrees treats a live mapping as stale once its last receipt is
# older than this (``mux_link.MAPPING_STALE_AFTER_SECONDS``).
_CONSUMER_STALE_AFTER_S = 45.0


def _entry(name: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "project": "proj",
        "worktree_id": name,
        "worktree_path": f"D:\\Src\\proj.worktrees\\{name}",
        "mux_session": name,
        "mux_bin": "fixture-mux",
        "session_incarnation": "sess:1",
        "panes": [{"pane_id": "%1", "role": "head", "live": True}],
        "attached_clients": 1,
        "live": True,
        "mapping_revision": 1,
        "observed_at": "2026-09-25T00:00:00Z",
    }
    base.update(overrides)
    return base


def test_default_backstop_keeps_a_slow_partially_failed_pass_inside_stale_window(tmp_path: Path) -> None:
    """A failed sequential pass aborts at the failing mapping and the next
    1 s tick restarts it from the first mapping, timed from the last
    successful pass's start. With five live mappings whose request and
    release each take 1.9 s (just under the 2 s deadline) and one failure
    on the fifth, every receipt gap must stay inside the staleness window."""
    call_s = 1.9
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    names = [f"wt-{index}" for index in range(5)]
    for name in names:
        assert registry.register(_entry(name))["applied"]
    clock = 0.0
    passes = 0
    receipts: dict[str, list[float]] = {name: [] for name in names}

    def publish(entry: dict[str, Any], *, ensure_monitor: bool) -> dict[str, Any]:
        nonlocal clock
        clock += call_s
        name = str(entry["worktree_id"])
        applied = not (passes == 1 and name == names[-1])
        if applied:
            receipts[name].append(clock)
        clock += call_s
        return {"applied": applied}

    last_at: float | None = None
    published: str | None = None
    while clock < 240.0:
        now = clock
        if mux_mapping_registry.live_mapping_republish_due("gen-1", published, last_at, now):
            if mux_daemon_live.republish_live_mappings(registry, ensure_monitor=False, publish=publish):
                last_at, published = now, "gen-1"
            passes += 1
        clock += 1.0

    assert passes >= 3
    for name in names:
        gaps = [later - earlier for earlier, later in zip(receipts[name], receipts[name][1:])]
        assert gaps and max(gaps) < _CONSUMER_STALE_AFTER_S, (name, gaps)


def _require_entry(
    registry: mux_mapping_registry.MuxMappingRegistry, project: str, worktree_id: str,
) -> dict[str, Any]:
    stored = registry.get(project, worktree_id)
    assert stored is not None
    return stored


def _recording_publish(
    published: list[tuple[str, bool]],
    *,
    should_apply: Callable[[dict[str, Any]], bool] | None = None,
) -> Callable[..., dict[str, Any]]:
    def _publish(entry: dict[str, Any], *, ensure_monitor: bool = False) -> dict[str, Any]:
        applied = True if should_apply is None else should_apply(entry)
        published.append((str(entry["worktree_id"]), bool(entry["live"])))
        return {"applied": applied}

    return _publish


def test_republish_retires_confirmed_absent_tmux_sessions_with_one_batch_call_per_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(_entry("wt-alive", mux_bin="tmux", session_incarnation="$1:100"))["applied"]
    assert registry.register(_entry("wt-dead", mux_bin="tmux", session_incarnation="$2:200"))["applied"]
    assert registry.register(
        _entry("wt-empty-server", mux_bin="/usr/bin/tmux", session_incarnation="$3:300")
    )["applied"]

    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        assert argv[1] == "list-sessions"
        if argv[0] == "tmux":
            return subprocess.CompletedProcess(argv, 0, stdout="wt-alive\t$1:100\n", stderr="")
        return subprocess.CompletedProcess(
            argv, 1, stdout="", stderr="no server running on /tmp/tmux-1000/default\n",
        )

    monkeypatch.setattr(mux_discovery, "run_mux_child", fake_run)
    published: list[tuple[str, bool]] = []
    publish = _recording_publish(published)

    assert mux_daemon_live.republish_live_mappings(registry, ensure_monitor=False, publish=publish)
    assert [argv[0] for argv in calls] == ["tmux", "/usr/bin/tmux"]
    assert _require_entry(registry, "proj", "wt-alive")["live"] is True
    assert _require_entry(registry, "proj", "wt-dead")["live"] is False
    assert _require_entry(registry, "proj", "wt-empty-server")["live"] is False
    assert ("wt-dead", False) in published
    assert ("wt-empty-server", False) in published
    assert ("wt-alive", True) in published
    assert ("wt-dead", True) not in published
    assert ("wt-empty-server", True) not in published

    # Subsequent backstop pass only checks and republishes the surviving live session.
    calls.clear()
    published.clear()
    assert mux_daemon_live.republish_live_mappings(registry, ensure_monitor=False, publish=publish)
    assert [argv[0] for argv in calls] == ["tmux"]
    assert published == [("wt-alive", True)]


def test_republish_retires_stale_native_incarnation_but_preserves_legacy_incarnation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(_entry("wt-replaced", mux_bin="tmux", session_incarnation="$1:100"))["applied"]
    assert registry.register(_entry("wt-legacy", mux_bin="tmux", session_incarnation="sess:1"))["applied"]

    monkeypatch.setattr(
        mux_discovery, "run_mux_child",
        lambda argv, **kw: subprocess.CompletedProcess(
            argv, 0, stdout="wt-replaced\t$9:900\nwt-legacy\t$5:500\n", stderr="",
        ),
    )
    published: list[tuple[str, bool]] = []
    assert mux_daemon_live.republish_live_mappings(
        registry, ensure_monitor=False, publish=_recording_publish(published),
    )
    assert _require_entry(registry, "proj", "wt-replaced")["live"] is False
    assert _require_entry(registry, "proj", "wt-legacy")["live"] is True
    assert published == [("wt-replaced", False), ("wt-legacy", True)]


def test_republish_psmux_uses_native_list_psmux_once_without_cli_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(_entry("wt-live", mux_bin="psmux", session_incarnation="$1:100"))["applied"]
    assert registry.register(
        _entry("wt-gone", mux_bin="C:\\tools\\psmux.exe", session_incarnation="$2:200")
    )["applied"]

    monkeypatch.setattr(mux_discovery, "run_mux_child", lambda *a, **k: pytest.fail("passive psmux CLI"))
    list_calls: list[float] = []

    def fake_list_psmux(*, timeout: float = 5.0) -> dict[str, Observation]:
        list_calls.append(timeout)
        return {"wt-live": Observation("present", clients=1, incarnation="$1:100")}

    monkeypatch.setattr(mux_discovery, "list_psmux", fake_list_psmux)
    published: list[tuple[str, bool]] = []
    assert mux_daemon_live.republish_live_mappings(
        registry, ensure_monitor=False, publish=_recording_publish(published),
    )
    assert len(list_calls) == 1
    assert _require_entry(registry, "proj", "wt-live")["live"] is True
    assert _require_entry(registry, "proj", "wt-gone")["live"] is False
    assert published == [("wt-gone", False), ("wt-live", True)]


@pytest.mark.parametrize("mux_bin,outcome", [
    ("tmux", subprocess.TimeoutExpired(["tmux", "list-sessions"], 2.0)),
    ("tmux", OSError("boom")),
    ("tmux", UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")),
    ("tmux", subprocess.CompletedProcess(["tmux", "list-sessions"], 1, stdout="", stderr="Permission denied\n")),
    ("tmux", subprocess.CompletedProcess(["tmux", "list-sessions"], 0, stdout="", stderr="warning\n")),
    ("tmux", subprocess.CompletedProcess(["tmux", "list-sessions"], 0, stdout="wt-1\tnot-native\n", stderr="")),
    ("psmux.exe", None),
    ("psmux.exe", {"wt-1": Observation("unknown", "timeout")}),
])
def test_republish_fails_closed_on_enumeration_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mux_bin: str, outcome: Any,
) -> None:
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(_entry("wt-1", mux_bin=mux_bin, session_incarnation="$1:100"))["applied"]
    before = registry.snapshot()

    if mux_bin == "psmux.exe":
        monkeypatch.setattr(mux_discovery, "run_mux_child", lambda *a, **k: pytest.fail("passive psmux CLI"))
        monkeypatch.setattr(mux_discovery, "list_psmux", lambda **kw: outcome)
    elif isinstance(outcome, BaseException):
        def raise_exc(*a: Any, **k: Any) -> Any:
            raise outcome

        monkeypatch.setattr(mux_discovery, "run_mux_child", raise_exc)
    else:
        monkeypatch.setattr(mux_discovery, "run_mux_child", lambda *a, **k: outcome)

    published: list[tuple[str, bool]] = []
    assert mux_daemon_live.republish_live_mappings(
        registry, ensure_monitor=False, publish=_recording_publish(published),
    )
    assert registry.snapshot() == before
    assert published == [("wt-1", True)]


def test_republish_retirement_does_not_clobber_concurrent_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(_entry("wt-1", mux_bin="tmux", session_incarnation="$1:100", mapping_revision=1))["applied"]

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        # Concurrent launcher replaces wt-1 before list-sessions returns its stale empty view.
        assert registry.register(
            _entry("wt-1", mux_bin="tmux", session_incarnation="$2:200", mapping_revision=2)
        )["applied"]
        return subprocess.CompletedProcess(
            argv, 1, stdout="", stderr="no server running on /tmp/tmux-1000/default\n",
        )

    monkeypatch.setattr(mux_discovery, "run_mux_child", fake_run)
    published: list[tuple[str, bool]] = []
    assert mux_daemon_live.republish_live_mappings(
        registry, ensure_monitor=False, publish=_recording_publish(published),
    )
    stored = _require_entry(registry, "proj", "wt-1")
    assert stored["live"] is True
    assert stored["session_incarnation"] == "$2:200"
    assert stored["mapping_revision"] == 2
    assert published == []


def test_republish_retirement_fences_same_revision_binary_only_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A same-revision replacement changing only mux_bin (same session name and
    legacy incarnation) must not be tombstoned based on absence from the old server."""
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(
        _entry("wt-1", mux_bin="tmux", session_incarnation="sess:1", mapping_revision=1)
    )["applied"]

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert registry.register(
            _entry("wt-1", mux_bin="/opt/tmux", session_incarnation="sess:1", mapping_revision=1)
        )["applied"]
        return subprocess.CompletedProcess(
            argv, 1, stdout="", stderr="no server running on /tmp/tmux-1000/default\n",
        )

    monkeypatch.setattr(mux_discovery, "run_mux_child", fake_run)
    published: list[tuple[str, bool]] = []
    assert mux_daemon_live.republish_live_mappings(
        registry, ensure_monitor=False, publish=_recording_publish(published),
    )
    stored = _require_entry(registry, "proj", "wt-1")
    assert stored["live"] is True
    assert stored["mux_bin"] == "/opt/tmux"
    assert published == []


def test_republish_retirement_fences_same_revision_session_name_only_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A same-revision replacement changing only mux_session (same mux_bin and
    incarnation) must not be tombstoned based on absence of the old session name."""
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(
        _entry("wt-1", mux_session="wt-old", mux_bin="tmux", session_incarnation="sess:1", mapping_revision=1)
    )["applied"]

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert registry.register(
            _entry("wt-1", mux_session="wt-new", mux_bin="tmux", session_incarnation="sess:1", mapping_revision=1)
        )["applied"]
        return subprocess.CompletedProcess(argv, 0, stdout="wt-new\t$9:900\n", stderr="")

    monkeypatch.setattr(mux_discovery, "run_mux_child", fake_run)
    published: list[tuple[str, bool]] = []
    assert mux_daemon_live.republish_live_mappings(
        registry, ensure_monitor=False, publish=_recording_publish(published),
    )
    stored = _require_entry(registry, "proj", "wt-1")
    assert stored["live"] is True
    assert stored["mux_session"] == "wt-new"
    assert published == []


def test_republish_continues_live_heartbeats_and_other_retries_when_one_tombstone_fails(
    tmp_path: Path,
) -> None:
    """An entry-specific tombstone rejection must stay queued and fail the pass,
    without suppressing healthy live heartbeats or other pending tombstone retries."""
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(
        _entry("wt-bad-tomb", mux_bin="tmux", session_incarnation="$1:100", mapping_revision=1)
    )["applied"]
    assert registry.register(
        _entry("wt-good-tomb", mux_bin="tmux", session_incarnation="$2:200", mapping_revision=1)
    )["applied"]
    assert registry.register(
        _entry("wt-alive", mux_bin="tmux", session_incarnation="$3:300", mapping_revision=1)
    )["applied"]

    now = [100.0]
    republisher = mux_daemon_live.LiveMappingRepublisher(
        verify_interval_s=20.0, clock=lambda: now[0],
    )
    reject_ids = {"wt-bad-tomb", "wt-good-tomb"}
    published: list[tuple[str, bool]] = []
    publish = _recording_publish(
        published, should_apply=lambda entry: str(entry["worktree_id"]) not in reject_ids,
    )

    # Pass 1: both tombstones fail, yet wt-alive still gets its live heartbeat.
    assert not republisher.republish(
        registry, ensure_monitor=False, publish=publish,
        enumerate_sessions=lambda _: {"wt-alive": "$3:300"},
    )
    assert ("wt-alive", True) in published
    assert republisher.has_pending_tombstones is True

    # Pass 2 (t=101): wt-bad-tomb still rejected, wt-good-tomb succeeds, and wt-alive still refreshes.
    now[0] = 101.0
    reject_ids.remove("wt-good-tomb")
    published.clear()
    assert not republisher.republish(
        registry, ensure_monitor=False, publish=publish,
        enumerate_sessions=lambda _: {"wt-alive": "$3:300"},
    )
    assert ("wt-bad-tomb", False) in published
    assert ("wt-good-tomb", False) in published
    assert ("wt-alive", True) in published
    assert republisher.has_pending_tombstones is True

    # Pass 3 (t=102): wt-bad-tomb finally succeeds; queue drains and pass succeeds.
    now[0] = 102.0
    reject_ids.clear()
    published.clear()
    assert republisher.republish(
        registry, ensure_monitor=False, publish=publish,
        enumerate_sessions=lambda _: {"wt-alive": "$3:300"},
    )
    assert published == [("wt-bad-tomb", False), ("wt-alive", True)]
    assert republisher.has_pending_tombstones is False


def test_republish_does_not_revive_mapping_torn_down_during_enumeration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent revisioned teardown during enumeration must not be overwritten
    by the stale live:true snapshot at the same mapping_revision."""
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(
        _entry("wt-teardown", mux_bin="tmux", session_incarnation="$1:100", mapping_revision=1)
    )["applied"]
    assert registry.register(
        _entry("wt-stay", mux_bin="tmux", session_incarnation="$2:200", mapping_revision=1)
    )["applied"]

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        # Teardown commits a same-revision tombstone while enumeration is in flight.
        assert registry.remove(
            "proj", "wt-teardown",
            mapping_revision=1, mux_session="wt-teardown", session_incarnation="$1:100",
        )["applied"]
        return subprocess.CompletedProcess(
            argv, 0, stdout="wt-teardown\t$1:100\nwt-stay\t$2:200\n", stderr="",
        )

    monkeypatch.setattr(mux_discovery, "run_mux_child", fake_run)
    published: list[tuple[str, bool]] = []
    assert mux_daemon_live.republish_live_mappings(
        registry, ensure_monitor=False, publish=_recording_publish(published),
    )
    assert _require_entry(registry, "proj", "wt-teardown")["live"] is False
    assert published == [("wt-stay", True)]


def test_republish_backs_off_verification_during_repeated_publish_failures(
    tmp_path: Path,
) -> None:
    """Repeated publication failures reuse recent verification for unchanged
    identities until verify_interval_s elapses, while immediately verifying
    changed or newly registered identities."""
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(
        _entry("wt-1", mux_bin="tmux", session_incarnation="$1:100", mapping_revision=1)
    )["applied"]

    now = [100.0]
    enumerations: list[str] = []

    def enumerate_sessions(mux_bin: str) -> dict[str, str | None]:
        enumerations.append(mux_bin)
        return {"wt-1": "$1:100", "wt-2": "$2:200"}

    republisher = mux_daemon_live.LiveMappingRepublisher(
        verify_interval_s=20.0, clock=lambda: now[0],
    )
    monitor_up = [False]
    published: list[tuple[str, bool]] = []
    publish = _recording_publish(published, should_apply=lambda _: monitor_up[0])

    # Tick 1 (t=100): verifies once, publish fails.
    assert not republisher.republish(
        registry, ensure_monitor=False, publish=publish, enumerate_sessions=enumerate_sessions,
    )
    assert len(enumerations) == 1

    # Ticks 2..5 (t=101..104): publish keeps failing, no repeated enumeration.
    for step in range(1, 5):
        now[0] = 100.0 + step
        assert not republisher.republish(
            registry, ensure_monitor=False, publish=publish, enumerate_sessions=enumerate_sessions,
        )
    assert len(enumerations) == 1

    # New mapping identity at t=105 triggers verification for the new identity only.
    now[0] = 105.0
    assert registry.register(
        _entry("wt-2", mux_bin="tmux", session_incarnation="$2:200", mapping_revision=1)
    )["applied"]
    assert not republisher.republish(
        registry, ensure_monitor=False, publish=publish, enumerate_sessions=enumerate_sessions,
    )
    assert len(enumerations) == 2

    # Replacing wt-1's identity in-place at t=106 triggers immediate verification.
    now[0] = 106.0
    assert registry.register(
        _entry("wt-1", mux_bin="tmux", session_incarnation="$9:900", mapping_revision=2)
    )["applied"]
    assert not republisher.republish(
        registry, ensure_monitor=False, publish=publish, enumerate_sessions=enumerate_sessions,
    )
    assert len(enumerations) == 3

    # Backstop interval elapses for wt-2 (t=125) and monitor recovers.
    now[0] = 125.0
    monitor_up[0] = True
    published.clear()
    assert republisher.republish(
        registry, ensure_monitor=False, publish=publish, enumerate_sessions=enumerate_sessions,
    )
    assert len(enumerations) == 4
    assert ("wt-2", True) in published


def test_daemon_foreground_backs_off_verification_across_repeated_publish_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In run_daemon_foreground, repeated publication failures with a present
    monitor generation must not re-run batch list-sessions on every poll tick."""
    registry = mux_mapping_registry.MuxMappingRegistry(mux_daemon.registry_path(tmp_path))
    assert registry.register(
        _entry("wt-1", mux_bin="tmux", session_incarnation="$1:100", mapping_revision=1)
    )["applied"]
    lock = tmp_path / "status-monitor.lock"
    lock.write_text(json.dumps({"managed_mux_generation": "gen-outage"}), encoding="utf-8")
    monkeypatch.setattr(mux_daemon, "_status_monitor_lock_path", lambda: lock)
    monkeypatch.setattr(mux_attached_clients.AttachedClientObserver, "observe", lambda self, reg: None)
    monkeypatch.setattr(restart_observer.RestartObserver, "observe", lambda self, reg: None)

    list_calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        list_calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="wt-1\t$1:100\n", stderr="")

    monkeypatch.setattr(mux_discovery, "run_mux_child", fake_run)
    publish_attempts: list[str] = []

    def failing_publish(entry: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        publish_attempts.append(str(entry["worktree_id"]))
        return {"applied": False, "reason": "monitor-unavailable"}

    monkeypatch.setattr(mux_daemon, "publish_live_observation", failing_publish)
    assert mux_daemon.run_daemon_foreground(
        tmp_path, poll_interval_s=0, max_iterations=5, backstop_interval_s=20.0,
    ) == 0
    assert len(publish_attempts) == 5
    assert len(list_calls) == 1


def test_republish_refreshes_identity_after_tombstone_retry_with_cached_verification(
    tmp_path: Path,
) -> None:
    """When verification is cached and a pending tombstone retry overlaps a
    concurrent teardown of another mapping, the torn-down mapping must not be
    republished as live:true at the same revision."""
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(
        _entry("wt-dead", mux_bin="tmux", session_incarnation="$1:100", mapping_revision=1)
    )["applied"]
    assert registry.register(
        _entry("wt-stay", mux_bin="tmux", session_incarnation="$2:200", mapping_revision=1)
    )["applied"]

    now = [100.0]
    enumerations: list[str] = []

    def enumerate_sessions(mux_bin: str) -> dict[str, str | None]:
        enumerations.append(mux_bin)
        return {"wt-stay": "$2:200"}

    republisher = mux_daemon_live.LiveMappingRepublisher(
        verify_interval_s=20.0, clock=lambda: now[0],
    )
    monitor_up = [False]
    published: list[tuple[str, bool]] = []

    def publish(entry: dict[str, Any], *, ensure_monitor: bool = False) -> dict[str, Any]:
        wid = str(entry["worktree_id"])
        live = bool(entry["live"])
        published.append((wid, live))
        if monitor_up[0] and wid == "wt-dead" and not live:
            # Concurrent teardown commits a same-revision tombstone for wt-stay
            # while wt-dead's pending tombstone is being retried.
            assert registry.remove(
                "proj", "wt-stay",
                mapping_revision=1, mux_session="wt-stay", session_incarnation="$2:200",
            )["applied"]
        return {"applied": monitor_up[0]}

    # Pass 1 (monitor down): wt-dead retires + queues pending tombstone; wt-stay verification cached.
    assert not republisher.republish(
        registry, ensure_monitor=False, publish=publish, enumerate_sessions=enumerate_sessions,
    )
    assert len(enumerations) == 1
    assert republisher.has_pending_tombstones is True

    # Pass 2 (t=101, verification cached, monitor recovers): wt-dead tombstone retry succeeds
    # while wt-stay is torn down concurrently -> wt-stay must NOT be republished as live:true.
    now[0] = 101.0
    monitor_up[0] = True
    published.clear()
    assert republisher.republish(
        registry, ensure_monitor=False, publish=publish, enumerate_sessions=enumerate_sessions,
    )
    assert len(enumerations) == 1
    assert _require_entry(registry, "proj", "wt-stay")["live"] is False
    assert published == [("wt-dead", False)]


def test_republish_retains_failed_tombstone_and_retries_after_monitor_recovery(
    tmp_path: Path,
) -> None:
    """A tombstone whose delivery fails marks the pass failed, stays queued even
    when no live mappings remain, and is delivered once the monitor recovers."""
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(
        _entry("wt-dead", mux_bin="tmux", session_incarnation="$1:100", mapping_revision=1)
    )["applied"]

    republisher = mux_daemon_live.LiveMappingRepublisher()
    monitor_up = [False]
    published: list[tuple[str, bool]] = []
    publish = _recording_publish(published, should_apply=lambda _: monitor_up[0])

    # Enumeration confirms wt-dead is absent, retires it on disk, but tombstone delivery fails.
    assert not republisher.republish(
        registry, ensure_monitor=False, publish=publish, enumerate_sessions=lambda _: {},
    )
    assert _require_entry(registry, "proj", "wt-dead")["live"] is False
    assert not registry.has_any_live()
    assert republisher.has_pending_tombstones is True
    assert republisher.has_pending_work(registry) is True
    assert published == [("wt-dead", False)]

    # Monitor recovers: retry delivers the pending tombstone and drains the queue.
    monitor_up[0] = True
    published.clear()
    assert republisher.republish(
        registry, ensure_monitor=False, publish=publish,
        enumerate_sessions=lambda _: pytest.fail("no live entries to enumerate"),
    )
    assert published == [("wt-dead", False)]
    assert republisher.has_pending_tombstones is False
    assert republisher.has_pending_work(registry) is False


def test_republish_tombstone_clears_real_managed_mux_cache_and_unblocks_reclaim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real consumer proof across mux-live-v1 -> ManagedMuxCache -> status-monitor union -> reclaim."""
    monkeypatch.syspath_prepend(str(_AGENT_WORKTREES_SRC))
    mux_link = importlib.import_module("agent_worktrees.mux_link")
    status_monitor_runtime = importlib.import_module("agent_worktrees.status_monitor_runtime")
    reclaim_cli = importlib.import_module("agent_worktrees.reclaim_cli")
    worktrees_client = importlib.import_module("agent_worktrees.worktrees_client")

    cache = mux_link.ManagedMuxCache(tmp_path / "mux-cache.json")
    server = CoalescingServer(mux_link.build_compute(cache), linger_seconds=5.0, subscriber_ttl=30.0)
    server.start()
    lock = tmp_path / "status-monitor.lock"
    rv = server.rendezvous()
    lock.write_text(json.dumps({
        "managed_mux_endpoint": rv["endpoint"],
        "managed_mux_token": rv["token"],
        "managed_mux_generation": rv["generation"],
    }), encoding="utf-8")

    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(
        _entry("wt-dead", mux_session="wt-dead", mux_bin="tmux", session_incarnation="$1:100")
    )["applied"]

    live_stdout = ["wt-dead\t$1:100\n"]
    live_rc = [0]
    live_stderr = [""]

    monkeypatch.setattr(
        mux_discovery, "run_mux_child",
        lambda argv, **kw: subprocess.CompletedProcess(
            argv, live_rc[0], stdout=live_stdout[0], stderr=live_stderr[0],
        ),
    )
    monkeypatch.setattr(reclaim_cli.cfg, "project_name", lambda: "proj")
    monkeypatch.setattr(
        worktrees_client, "read_current",
        lambda request, *, recover: {
            "worktrees": [{
                "id": "wt-dead",
                "mux_session": "wt-dead" in status_monitor_runtime._monitor_managed_session_union(cache, {})[1],
                "fact_provenance": {
                    "session": {"quality": "current"},
                    "mux": {"quality": "current"},
                },
            }],
            "projection": {"quality": "current", "observed_at": 200, "revision": 1},
        },
    )

    try:
        # 1. While session exists, backstop publishes it live and ManagedMuxCache keeps mux_session=True.
        assert mux_daemon._republish_live_mappings(
            registry, ensure_monitor=False, status_monitor_lock=lambda: lock,
        )
        assert cache.live_session_names() == {"wt-dead"}
        assert status_monitor_runtime._monitor_managed_session_union(cache, {})[1] == {"wt-dead"}
        assert not reclaim_cli._confirm_clear_publication("wt-dead", after=100, timeout=0)["confirmed"]

        # 2. Session crashes without calling remove_mapping: mux-mapping.json still says live=True.
        live_rc[0] = 1
        live_stdout[0] = ""
        live_stderr[0] = "no server running on /tmp/tmux-1000/default\n"
        assert _require_entry(registry, "proj", "wt-dead")["live"] is True

        # 3. Next periodic verification retires the mapping and publishes live=False over mux-live-v1.
        assert mux_daemon._republish_live_mappings(
            registry, ensure_monitor=False, status_monitor_lock=lambda: lock,
        )
        assert _require_entry(registry, "proj", "wt-dead")["live"] is False
        assert cache.live_session_names() == set()
        assert cache.has_any_live() is False
        assert status_monitor_runtime._monitor_managed_session_union(cache, {})[1] == set()
        assert reclaim_cli._confirm_clear_publication("wt-dead", after=100, timeout=1)["confirmed"] is True
    finally:
        cache.close()
        server.close()


@pytest.mark.parametrize(
    "outage_result",
    [
        {"applied": False, "reason": "monitor-unavailable"},
        {"applied": False, "reason": "closed"},
        {"applied": False},
    ],
)
def test_republish_continues_past_stale_revision_rejection_and_retries_outages(
    tmp_path: Path, outage_result: dict[str, Any],
) -> None:
    """A per-entry stale_revision rejection must not head-of-line block later
    valid mappings, while genuine monitor outages and unclassified failures
    still return False so the caller retries them."""
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(
        _entry("wt-stale-a", mux_bin="tmux", session_incarnation="$1:100", mapping_revision=2)
    )["applied"]
    assert registry.register(
        _entry("wt-stale-b", mux_bin="tmux", session_incarnation="$2:200", mapping_revision=1)
    )["applied"]
    assert registry.register(
        _entry("wt-valid", mux_bin="tmux", session_incarnation="$3:300", mapping_revision=2)
    )["applied"]

    live_map: dict[str, str | None] = {
        "wt-stale-a": "$1:100", "wt-stale-b": "$2:200", "wt-valid": "$3:300",
    }
    republisher = mux_daemon_live.LiveMappingRepublisher()

    # Pass 1: stale_revision on earlier rows must not block wt-valid, and pass completes.
    attempted: list[str] = []

    def publish_with_stale(entry: dict[str, Any], *, ensure_monitor: bool = False) -> dict[str, Any]:
        wid = str(entry["worktree_id"])
        attempted.append(wid)
        if wid == "wt-stale-a":
            return {"applied": False, "reason": "stale_revision", "current_revision": 5}
        if wid == "wt-stale-b":
            return {"applied": False, "reason": "stale_revision", "current_revision": 14}
        return {"applied": True, "revision": int(entry["mapping_revision"])}

    assert republisher.republish(
        registry, ensure_monitor=False, publish=publish_with_stale,
        enumerate_sessions=lambda _: live_map,
    ) is True
    assert attempted == ["wt-stale-a", "wt-stale-b", "wt-valid"]
    # Registry revisions remain untouched (no revision reset or fencing bypass).
    assert _require_entry(registry, "proj", "wt-stale-a")["mapping_revision"] == 2
    assert _require_entry(registry, "proj", "wt-stale-b")["mapping_revision"] == 1

    # Pass 2: a genuine outage or unclassified non-applied result still fails the pass for retry.
    attempted.clear()

    def publish_with_outage(entry: dict[str, Any], *, ensure_monitor: bool = False) -> dict[str, Any]:
        wid = str(entry["worktree_id"])
        attempted.append(wid)
        if wid == "wt-stale-a":
            return {"applied": False, "reason": "stale_revision", "current_revision": 5}
        if wid == "wt-stale-b":
            return dict(outage_result)
        return {"applied": True, "revision": int(entry["mapping_revision"])}

    assert republisher.republish(
        registry, ensure_monitor=False, publish=publish_with_outage,
        enumerate_sessions=lambda _: live_map,
    ) is False
    assert attempted == ["wt-stale-a", "wt-stale-b"]


def test_republish_stale_revision_tombstone_does_not_stick_pending_queue(
    tmp_path: Path,
) -> None:
    """A stale_revision rejection on a tombstone means the monitor already holds
    a newer revision; neither initial retirement nor pending retry should trap
    the tombstone in _pending_tombstones forever."""
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(
        _entry("wt-stale-dead", mux_bin="tmux", session_incarnation="$1:100", mapping_revision=2)
    )["applied"]
    assert registry.register(
        _entry("wt-retry-dead", mux_bin="tmux", session_incarnation="$2:200", mapping_revision=1)
    )["applied"]
    assert registry.register(
        _entry("wt-alive", mux_bin="tmux", session_incarnation="$3:300", mapping_revision=2)
    )["applied"]

    now = [100.0]
    republisher = mux_daemon_live.LiveMappingRepublisher(
        verify_interval_s=20.0, clock=lambda: now[0],
    )
    retry_outage = [True]
    published: list[tuple[str, bool]] = []

    def publish(entry: dict[str, Any], *, ensure_monitor: bool = False) -> dict[str, Any]:
        wid = str(entry["worktree_id"])
        published.append((wid, bool(entry["live"])))
        if wid == "wt-stale-dead":
            return {"applied": False, "reason": "stale_revision", "current_revision": 5}
        if wid == "wt-retry-dead":
            if retry_outage[0]:
                return {"applied": False, "reason": "monitor-unavailable"}
            return {"applied": False, "reason": "stale_revision", "current_revision": 3}
        return {"applied": True, "revision": int(entry["mapping_revision"])}

    # Pass 1: wt-stale-dead is terminally fenced (not queued); wt-retry-dead hits outage (queued).
    assert republisher.republish(
        registry, ensure_monitor=False, publish=publish,
        enumerate_sessions=lambda _: {"wt-alive": "$3:300"},
    ) is False
    assert ("wt-alive", True) in published
    assert republisher.has_pending_tombstones is True

    # Pass 2: monitor recovers and reports stale_revision for wt-retry-dead -> queue drains.
    now[0] = 101.0
    retry_outage[0] = False
    published.clear()
    assert republisher.republish(
        registry, ensure_monitor=False, publish=publish,
        enumerate_sessions=lambda _: {"wt-alive": "$3:300"},
    ) is True
    assert published == [("wt-retry-dead", False), ("wt-alive", True)]
    assert republisher.has_pending_tombstones is False


def test_republish_real_managed_mux_cache_preserves_fencing_and_publishes_later_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real consumer proof over mux-live-v1 -> ManagedMuxCache: a leading stale
    revision keeps its higher cached revision fenced while later valid rows
    (including reviving an older cached tombstone) still publish and advance
    the daemon's backstop cadence without spin-looping."""
    monkeypatch.syspath_prepend(str(_AGENT_WORKTREES_SRC))
    mux_link = importlib.import_module("agent_worktrees.mux_link")

    cache = mux_link.ManagedMuxCache(tmp_path / "mux-cache.json")
    assert cache.apply_observation({
        "project": "proj",
        "worktree_id": "wt-stale",
        "mux_session": "wt-stale",
        "session_incarnation": "$1:500",
        "panes": [{"pane_id": "%1", "role": "head", "live": True}],
        "attached_clients": 1,
        "live": True,
        "mapping_revision": 5,
    }) == {"applied": True, "revision": 5}
    assert cache.apply_observation({
        "project": "proj",
        "worktree_id": "wt-revive",
        "mux_session": "wt-revive",
        "session_incarnation": "$2:100",
        "panes": [{"pane_id": "%2", "role": "head", "live": False}],
        "attached_clients": 0,
        "live": False,
        "mapping_revision": 1,
    }) == {"applied": True, "revision": 1}

    server = CoalescingServer(mux_link.build_compute(cache), linger_seconds=5.0, subscriber_ttl=30.0)
    server.start()
    lock = tmp_path / "status-monitor.lock"
    rv = server.rendezvous()
    lock.write_text(json.dumps({
        "managed_mux_endpoint": rv["endpoint"],
        "managed_mux_token": rv["token"],
        "managed_mux_generation": rv["generation"],
    }), encoding="utf-8")

    registry = mux_mapping_registry.MuxMappingRegistry(mux_daemon.registry_path(tmp_path))
    assert registry.register(
        _entry("wt-stale", mux_session="wt-stale", mux_bin="tmux",
               session_incarnation="$1:200", mapping_revision=2)
    )["applied"]
    assert registry.register(
        _entry("wt-revive", mux_session="wt-revive", mux_bin="tmux",
               session_incarnation="$2:200", mapping_revision=2)
    )["applied"]
    assert registry.register(
        _entry("wt-new", mux_session="wt-new", mux_bin="tmux",
               session_incarnation="$3:100", mapping_revision=1)
    )["applied"]

    monkeypatch.setattr(
        mux_discovery, "run_mux_child",
        lambda argv, **kw: subprocess.CompletedProcess(
            argv, 0,
            stdout="wt-stale\t$1:200\nwt-revive\t$2:200\nwt-new\t$3:100\n",
            stderr="",
        ),
    )
    monkeypatch.setattr(mux_daemon, "_status_monitor_lock_path", lambda: lock)
    monkeypatch.setattr(mux_attached_clients.AttachedClientObserver, "observe", lambda self, reg: None)
    monkeypatch.setattr(restart_observer.RestartObserver, "observe", lambda self, reg: None)

    republish_calls: list[bool] = []
    real_republish = mux_daemon._republish_live_mappings

    def spy_republish(*args: Any, **kwargs: Any) -> bool:
        outcome = real_republish(*args, **kwargs)
        republish_calls.append(outcome)
        return outcome

    monkeypatch.setattr(mux_daemon, "_republish_live_mappings", spy_republish)

    try:
        assert mux_daemon.run_daemon_foreground(
            tmp_path, poll_interval_s=0, max_iterations=4, backstop_interval_s=20.0,
        ) == 0
        # Daemon completed the pass on tick 1 and did not spin on ticks 2..4.
        assert republish_calls == [True]
        # Revision fencing preserved on wt-stale (remained at rev 5, not regressed to rev 2).
        stale_cached = cache.get("proj", "wt-stale")
        assert stale_cached is not None
        assert stale_cached["mapping_revision"] == 5
        assert stale_cached["session_incarnation"] == "$1:500"
        # Later valid rows published despite leading stale_revision rejection.
        revived_cached = cache.get("proj", "wt-revive")
        assert revived_cached is not None
        assert revived_cached["live"] is True
        assert revived_cached["mapping_revision"] == 2
        new_cached = cache.get("proj", "wt-new")
        assert new_cached is not None
        assert new_cached["live"] is True
        assert new_cached["mapping_revision"] == 1
        assert {"wt-revive", "wt-new"}.issubset(cache.live_session_names())
    finally:
        cache.close()
        server.close()
