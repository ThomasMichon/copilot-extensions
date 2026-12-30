"""Focused bounded deadline, fetch, mux, and parallel classification tests for ``cmd_status`` (#17875)."""

from __future__ import annotations

import argparse
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Literal

import pytest

from agent_worktrees import (
    __main__ as core,
    config as cfg,
    git_ops,
    list_watchdog,
    output,
    profile_assignment,
    push_timeout,
    sessions,
    status_cli,
    tracking,
)
from agent_worktrees.git_state_types import WorktreeState, WorktreeStateInfo


def _make_record(
    tmp_path: Path,
    wid: str,
    *,
    repo: str = "repo",
    status: Literal["active", "finalized"] = "active",
) -> tracking.WorktreeRecord:
    wt = tmp_path / wid
    wt.mkdir(exist_ok=True)
    (wt / ".git").write_text("gitdir: /nonexistent\n", encoding="utf-8")
    return tracking.WorktreeRecord(
        worktree_id=wid,
        branch=f"worktree/{wid}",
        worktree_path=str(wt),
        repo=repo,
        machine="host",
        platform=cfg.detect_platform(),
        started_at="2026-12-30T00:00:00",
        last_resumed_at="2026-12-30T00:00:00",
        resume_count=0,
        title=f"Title {wid}",
        status=status,
        completed_at=None,
    )


def _setup_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    records: list[tracking.WorktreeRecord],
    *,
    extra_repos: dict[str, cfg.RepoConfig] | None = None,
) -> tuple[list[dict[str, Any]], cfg.Config]:
    anchor = tmp_path / "anchor"
    anchor.mkdir(exist_ok=True)
    repo_cfg = cfg.RepoConfig(
        anchor=str(anchor),
        worktree_root=str(tmp_path),
        remote="origin",
        default_branch="dev",
    )
    repos = {"repo": repo_cfg, **(extra_repos or {})}
    config = cfg.Config(
        srcroot=str(tmp_path),
        machine="host",
        platform=cfg.detect_platform(),
        repo_name="repo",
        repos=repos,
    )
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(profile_assignment, "maintain", lambda: None)
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *a, **k: tmp_path / "tracking")
    monkeypatch.setattr(tracking, "list_records", lambda *a, **k: records)
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda _recs: sessions.SessionContext())
    monkeypatch.setattr(core, "_build_active_paths", lambda _recs, _ctx: set())
    monkeypatch.setattr(output, "_json_output", emitted.append)
    return emitted, config


def test_status_classifies_records_in_parallel_and_preserves_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [_make_record(tmp_path, f"wt-{i}") for i in range(4)]
    emitted, _ = _setup_status(tmp_path, monkeypatch, records)
    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda _r: True)

    barrier = threading.Barrier(4, timeout=5.0)
    active = 0
    max_active = 0
    guard = threading.Lock()

    def parallel_classify(
        worktree_path: str, branch: str, **_kwargs: Any,
    ) -> WorktreeStateInfo:
        nonlocal active, max_active
        with guard:
            active += 1
            max_active = max(max_active, active)
        barrier.wait()
        with guard:
            active -= 1
        return WorktreeStateInfo(state=WorktreeState.WIP, ahead=1, title=Path(worktree_path).name)

    monkeypatch.setattr(git_ops, "classify_worktree", parallel_classify)
    monkeypatch.setenv("AGENT_WORKTREES_CLASSIFY_WORKERS", "4")

    args = argparse.Namespace(json=True, history=False, mux_details=False)
    assert status_cli.cmd_status(args) == 0
    assert max_active >= 2
    assert len(emitted) == 1
    assert [row["id"] for row in emitted[0]["worktrees"]] == ["wt-0", "wt-1", "wt-2", "wt-3"]
    assert "degraded" not in emitted[0]
    assert "deadline_exceeded" not in emitted[0]


def test_status_bounds_anchor_fetch_and_only_confirms_anchor_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    other_anchor = tmp_path / "other-anchor"
    other_anchor.mkdir()
    other_cfg = cfg.RepoConfig(
        anchor=str(other_anchor), worktree_root=str(tmp_path), remote="origin", default_branch="main",
    )
    records = [
        _make_record(tmp_path, "wt-a", repo="repo"),
        _make_record(tmp_path, "wt-b", repo="other"),
    ]
    emitted, _ = _setup_status(tmp_path, monkeypatch, records, extra_repos={"other": other_cfg})
    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda _r: False)
    monkeypatch.setattr(git_ops, "has_remote", lambda *_a, **_k: True)

    fetch_seen: list[dict[str, Any]] = []
    confirmed: list[str] = []

    def bounded_fetch(
        remote: str, *, cwd: str | Path, timeout: float | None = None, branch: str | None = None,
    ) -> None:
        fetch_seen.append({"remote": remote, "cwd": str(cwd), "timeout": timeout, "branch": branch})

    monkeypatch.setattr(git_ops, "fetch", bounded_fetch)
    monkeypatch.setattr(tracking, "record_repo_fetch_confirmed", confirmed.append)
    monkeypatch.setattr(
        git_ops, "classify_worktree",
        lambda *_a, **_k: WorktreeStateInfo(state=WorktreeState.UNUSED),
    )

    args = argparse.Namespace(json=True, history=False, mux_details=False)
    assert status_cli.cmd_status(args) == 0
    assert len(fetch_seen) == 1
    assert fetch_seen[0]["branch"] == "dev"
    assert fetch_seen[0]["timeout"] is not None
    assert 0.0 < fetch_seen[0]["timeout"] <= status_cli.STATUS_FETCH_TIMEOUT_SECONDS
    # Default anchor fetch must confirm "repo" only, never distinct configured repo "other".
    assert confirmed == ["repo"]
    assert len(emitted) == 1


def test_status_deadline_degrades_skipped_finalized_rows_without_advertising_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    records = [
        _make_record(tmp_path, "wt-final", status="finalized"),
        _make_record(tmp_path, "wt-active", status="active"),
    ]
    emitted, _ = _setup_status(tmp_path, monkeypatch, records)
    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda _r: True)
    monkeypatch.setattr(git_ops, "_windows_observation", lambda: False)
    classify_calls: list[str] = []

    def _record_classify(path: str, *_a: Any, **_k: Any) -> WorktreeStateInfo:
        classify_calls.append(path)
        return WorktreeStateInfo(state=WorktreeState.WIP)

    monkeypatch.setattr(git_ops, "classify_worktree", _record_classify)

    # Already-expired deadline simulates exhausted command budget before classification.
    expired = list_watchdog.ListDeadline(deadline=time.monotonic() - 1.0)
    args = argparse.Namespace(json=True, history=False, mux_details=False)
    assert status_cli._cmd_status_fleet(args, deadline=expired) == 0
    assert classify_calls == []
    assert len(emitted) == 1
    payload = emitted[0]
    assert payload["degraded"] is True
    assert payload["deadline_exceeded"] is True
    by_id = {row["id"]: row for row in payload["worktrees"]}
    for wid in ("wt-final", "wt-active"):
        row = by_id[wid]
        assert row["state"] == "unknown"
        assert row["classification_unavailable"] is True
        # Must NEVER advertise finalized/skipped rows as clean or 0-dirty.
        assert "cleanup_bucket" not in row
        assert "closure" not in row
        assert "dirty" not in row

    # Table mode must also refuse to print "All worktrees are active." when rows were skipped.
    table_args = argparse.Namespace(json=False, history=False, mux_details=False)
    assert status_cli._cmd_status_fleet(table_args, deadline=expired) == 0
    out = capsys.readouterr().out
    assert "All worktrees are active." not in out
    assert "Status degraded:" in out


def test_windows_cleanup_reserve_skips_git_and_sets_deadline_exceeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [_make_record(tmp_path, "wt-a")]
    emitted, _ = _setup_status(tmp_path, monkeypatch, records)
    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda _r: True)
    monkeypatch.setattr(git_ops, "_windows_observation", lambda: True)
    calls: list[str] = []

    def _record_win_classify(path: str, *_a: Any, **_k: Any) -> WorktreeStateInfo:
        calls.append(path)
        return WorktreeStateInfo(state=WorktreeState.WIP)

    monkeypatch.setattr(git_ops, "classify_worktree", _record_win_classify)

    # 2s left < OBSERVATION_CLEANUP_SECONDS (5s): not expired yet, but insufficient probe budget.
    tight = list_watchdog.ListDeadline(deadline=time.monotonic() + 2.0)
    args = argparse.Namespace(json=True, history=False, mux_details=False)
    assert status_cli._cmd_status_fleet(args, deadline=tight) == 0
    assert calls == []
    assert emitted[0]["degraded"] is True
    assert emitted[0]["deadline_exceeded"] is True
    assert emitted[0]["worktrees"][0]["state"] == "unknown"
    assert emitted[0]["worktrees"][0]["classification_unavailable"] is True


def test_posix_probe_deadline_scope_caps_in_flight_git_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: /nonexistent\n", encoding="utf-8")
    seen_timeouts: list[float] = []

    def fake_git(*args: str, timeout: float | None = None, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if timeout is not None:
            seen_timeouts.append(timeout)
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    def _fake_branch(_p: Path, timeout: float | None = None) -> str:
        if timeout is not None:
            seen_timeouts.append(timeout)
        return "worktree/x"

    monkeypatch.setattr(git_ops, "_windows_observation", lambda: False)
    monkeypatch.setattr(git_ops, "git", fake_git)
    monkeypatch.setattr(git_ops, "_get_current_branch_safe", _fake_branch)

    with push_timeout.probe_deadline_scope(time.monotonic() + 1.5):
        git_ops.classify_worktree(
            str(wt), "worktree/x", fetch=False, remote="origin", default_branch="dev",
        )
    assert seen_timeouts
    assert all(0.0 < t <= 1.6 for t in seen_timeouts)

    # Expired scope immediately degrades POSIX classify_worktree to UNKNOWN without spawning Git.
    spawned: list[tuple[str, ...]] = []

    def _record_spawn(*a: str, **_k: Any) -> subprocess.CompletedProcess[str]:
        spawned.append(a)
        return subprocess.CompletedProcess(["git", *a], 0, "", "")

    monkeypatch.setattr(git_ops, "git", _record_spawn)
    with push_timeout.probe_deadline_scope(time.monotonic() - 0.5):
        info = git_ops.classify_worktree(
            str(wt), "worktree/x", fetch=False, remote="origin", default_branch="dev",
        )
    assert info.state == WorktreeState.UNKNOWN
    assert spawned == []


def test_status_mux_bounded_uses_short_budget_and_sessions_platform_seam(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions, "platform", type("P", (), {"system": staticmethod(lambda: "Linux")})())
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda **_k: None)
    mux_timeouts: list[float] = []

    def slow_has_mux(_wt_id: str, *, strict: bool = False, timeout: float = 0.0) -> bool:
        del strict
        mux_timeouts.append(timeout)
        return False

    monkeypatch.setattr(sessions, "has_mux_session", slow_has_mux)
    monkeypatch.setattr(status_cli, "STATUS_MUX_BUDGET_SECONDS", 0.25)

    # Command has 30s remaining, but mux is capped to STATUS_MUX_BUDGET_SECONDS (0.25s).
    cmd_deadline = list_watchdog.ListDeadline(deadline=time.monotonic() + 30.0)
    mux_map, degraded, timed_out = status_cli._status_mux_bounded(["wt-1", "wt-2"], cmd_deadline)
    assert not degraded and not timed_out
    assert set(mux_map) == {"wt-1", "wt-2"}
    assert mux_timeouts and all(0.0 < t <= 0.3 for t in mux_timeouts)


def test_probe_timeout_before_command_deadline_marks_finalized_row_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [_make_record(tmp_path, "wt-final", status="finalized")]
    emitted, _ = _setup_status(tmp_path, monkeypatch, records)
    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda _r: True)
    monkeypatch.setattr(git_ops, "_windows_observation", lambda: False)
    # Simulate a per-probe timeout returning UNKNOWN while 20s remain on the command deadline.
    monkeypatch.setattr(
        git_ops, "classify_worktree",
        lambda *_a, **_k: WorktreeStateInfo(state=WorktreeState.UNKNOWN),
    )

    plenty = list_watchdog.ListDeadline(deadline=time.monotonic() + 20.0)
    args = argparse.Namespace(json=True, history=False, mux_details=False)
    assert status_cli._cmd_status_fleet(args, deadline=plenty) == 0
    payload = emitted[0]
    assert payload["degraded"] is True
    assert "deadline_exceeded" not in payload
    row = payload["worktrees"][0]
    assert row["state"] == "unknown"
    assert row["classification_unavailable"] is True
    assert "cleanup_bucket" not in row
    assert "closure" not in row
    assert "dirty" not in row


def test_unresolved_cleanup_errors_propagate_and_settle_every_worker_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [_make_record(tmp_path, "wt-1"), _make_record(tmp_path, "wt-2")]
    _setup_status(tmp_path, monkeypatch, records)
    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda _r: True)
    monkeypatch.setattr(git_ops, "_windows_observation", lambda: True)
    monkeypatch.setenv("AGENT_WORKTREES_CLASSIFY_WORKERS", "2")

    settle_attempts: list[str] = []

    class _TrackedError(push_timeout.ObservationCleanupError):
        def __init__(self, label: str, *, settles: bool, op_err: BaseException | None = None) -> None:
            super().__init__(label)
            self._label = label
            self._settles = settles
            self._settled = False
            self.operation_error = op_err

        def try_settle(self) -> bool:
            settle_attempts.append(self._label)
            if self._settles:
                self._settled = True
                return True
            return False

    err1 = _TrackedError("e1", settles=False)
    err2 = _TrackedError("e2", settles=True)
    barrier = threading.Barrier(2, timeout=5.0)

    def failing_classify(path: str, *_a: Any, **_k: Any) -> WorktreeStateInfo:
        barrier.wait()
        raise (err1 if Path(path).name == "wt-1" else err2)

    monkeypatch.setattr(git_ops, "classify_worktree", failing_classify)
    args = argparse.Namespace(json=True, history=False, mux_details=False)
    tight = list_watchdog.ListDeadline(deadline=time.monotonic() + 6.0)
    with pytest.raises(push_timeout.ObservationCleanupError) as caught:
        status_cli._cmd_status_fleet(args, deadline=tight)
    assert caught.value is err1
    assert "e1" in settle_attempts and "e2" in settle_attempts


def test_profile_assignment_maintain_bounds_lock_wait_and_stops_on_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone

    state_file = tmp_path / "profile-assignments.json"
    monkeypatch.setattr(profile_assignment, "state_path", lambda: state_file)
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    state_file.write_text(
        '{"schema_version":1,"generation":0,"position":0,"assignments":['
        '{"policy":"p","selected_profile":"a","worktree_id":"wt-1","lane":"l","generation_key":"g1","launch_token":"t1","disposition":"pending","bag_generation":0,"bag_position":0,"assigned_at":"' + old_ts + '"},'
        '{"policy":"p","selected_profile":"a","worktree_id":"wt-2","lane":"l","generation_key":"g2","launch_token":"t2","disposition":"pending","bag_generation":0,"bag_position":0,"assigned_at":"' + old_ts + '"}'
        "]}",
        encoding="utf-8",
    )
    (tmp_path / "wt-1.yaml").write_text("", encoding="utf-8")
    (tmp_path / "wt-2.yaml").write_text("", encoding="utf-8")

    lock_timeouts: list[float | None] = []
    synced: list[str] = []
    expired_flag = [False]

    class _FakeDeadline:
        def expired(self) -> bool:
            return expired_flag[0]

        def remaining(self) -> float:
            return 0.0 if expired_flag[0] else 0.4

    class _RecordingLock(tracking._RecordLock):
        def __init__(self, path: Path, *, timeout: float = 2.0, **kw: Any) -> None:
            lock_timeouts.append(timeout)
            super().__init__(path, timeout=timeout, **kw)

    def _sync_first(wid: str, _a: Any, *, deadline: Any = None) -> bool:
        del deadline
        synced.append(wid)
        expired_flag[0] = True
        return True

    monkeypatch.setattr(tracking, "_RecordLock", _RecordingLock)
    monkeypatch.setattr(profile_assignment, "_sync_record_best_effort", _sync_first)
    # Even with history_limit=1, unsynced expired entries must survive compaction until synced.
    assert profile_assignment.maintain(history_limit=1, deadline=_FakeDeadline()) == 2
    assert lock_timeouts and all(t is not None and t <= 0.4 for t in lock_timeouts)
    assert synced == ["wt-1"]

    # A subsequent maintenance call with budget retries the skipped wt-2 reflection and compacts.
    expired_flag[0] = False

    def _sync_next(wid: str, _a: Any, *, deadline: Any = None) -> bool:
        del deadline
        synced.append(wid)
        return True

    monkeypatch.setattr(profile_assignment, "_sync_record_best_effort", _sync_next)
    profile_assignment.maintain(history_limit=1, deadline=None)
    assert "wt-2" in synced
    import json as _json
    assert len(_json.loads(state_file.read_text(encoding="utf-8"))["assignments"]) == 1

    # Repeated TTL-separated allocate() calls also clear record_sync_pending and stay bounded.
    alloc_state = tmp_path / "alloc-assignments.json"
    monkeypatch.setattr(profile_assignment, "state_path", lambda: alloc_state)
    policy = cfg.ProfileAssignmentPolicy(
        name="ab", armed=True, profiles=("p1", "p2"), eligible_lanes=("create",),
    )
    profiles = [
        cfg.CopilotProfile(name="p1", label="P1"),
        cfg.CopilotProfile(name="p2", label="P2"),
    ]
    t0 = datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc)
    for idx in range(4):
        profile_assignment.allocate(
            policy,
            profiles,
            worktree_id=f"wt-alloc-{idx}",
            lane="create",
            generation_key=f"gen-{idx}",
            now=t0 + timedelta(hours=idx * 2),
            ttl_seconds=60,
            history_limit=1,
        )
    persisted = _json.loads(alloc_state.read_text(encoding="utf-8"))["assignments"]
    assert len(persisted) == 1
    assert all(not item.get("record_sync_pending") for item in persisted)


def test_scan_sessions_fast_and_event_reads_stop_cooperatively_on_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import sessions_messages

    sroot = tmp_path / "session-state"
    (sroot / "s1").mkdir(parents=True)
    (sroot / "s2").mkdir(parents=True)
    (sroot / "s1" / "workspace.yaml").write_text("summary: First\nupdated_at: '2026-12-30T00:00:00Z'\n", encoding="utf-8")
    (sroot / "s2" / "workspace.yaml").write_text("summary: Second\nupdated_at: '2026-12-30T00:00:00Z'\n", encoding="utf-8")
    # Cold large events.jsonl for read_checked deadline test.
    (sroot / "s2" / "events.jsonl").write_text(
        '{"type":"user.message","timestamp":"2026-12-30T00:00:00Z"}\n' * 200,
        encoding="utf-8",
    )

    rec1 = _make_record(tmp_path, "wt-1")
    rec1.sessions = [tracking.SessionEntry(session_id="s1", started_at="2026-12-30T00:00:00Z")]
    rec2 = _make_record(tmp_path, "wt-2")
    rec2.sessions = [tracking.SessionEntry(session_id="s2", started_at="2026-12-30T00:00:00Z")]

    monkeypatch.setattr(sessions, "_session_state_dir", lambda: sroot)
    expired_flag = [False]
    real_enrich = sessions._enrich_session_dir

    def _enrich_then_expire(sdir: Path, sid: str, wt_path: str, ctx: sessions.SessionContext) -> None:
        real_enrich(sdir, sid, wt_path, ctx)
        if sid == "s1":
            expired_flag[0] = True

    class _StepDeadline:
        def expired(self) -> bool:
            return expired_flag[0]

    monkeypatch.setattr(sessions, "_enrich_session_dir", _enrich_then_expire)
    ctx = sessions.scan_sessions_fast([rec1, rec2], deadline=_StepDeadline())
    norm1 = sessions._normalize_path(rec1.worktree_path)
    norm2 = sessions._normalize_path(rec2.worktree_path)
    assert ctx.latest_summary.get(norm1) == "First"
    assert norm2 in ctx.unavailable_paths
    assert norm2 not in ctx.latest_summary

    # Expired probe_deadline_scope aborts read_checked cleanly without writing a partial sidecar.
    with push_timeout.probe_deadline_scope(time.monotonic() - 1.0):
        turns, last, ok = sessions_messages.read_checked(sroot / "s2")
    assert ok is False and turns == 0 and last is None
    assert not (sroot / "s2" / ".aw-turns.json").exists()

    # A corrupt sidecar is still repaired after a complete scan with budget remaining.
    (sroot / "s2" / ".aw-turns.json").write_text("{not valid json", encoding="utf-8")
    turns2, _last2, ok2 = sessions_messages.read_checked(sroot / "s2")
    assert turns2 == 200 and ok2 is False
    assert '"turns": 200' in (sroot / "s2" / ".aw-turns.json").read_text(encoding="utf-8")


def test_status_sole_entry_fallback_fetches_and_has_remote_timeout_before_deadline_keeps_flag_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    repo_cfg = cfg.RepoConfig(
        anchor=str(anchor), worktree_root=str(tmp_path), remote="origin", default_branch="dev",
    )
    # repo_name ("project") differs from sole entry key ("repo") in repos dict.
    config = cfg.Config(
        srcroot=str(tmp_path), machine="host", platform=cfg.detect_platform(),
        repo_name="project", repos={"repo": repo_cfg},
    )
    records = [_make_record(tmp_path, "wt-a", repo="repo")]
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(profile_assignment, "maintain", lambda **_k: 0)
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *a, **k: tmp_path / "tracking")
    monkeypatch.setattr(tracking, "list_records", lambda *a, **k: records)
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda *_a, **_k: sessions.SessionContext())
    monkeypatch.setattr(core, "_build_active_paths", lambda _r, _c: set())
    monkeypatch.setattr(output, "_json_output", emitted.append)
    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda _r: False)
    monkeypatch.setattr(
        git_ops, "classify_worktree",
        lambda *_a, **_k: WorktreeStateInfo(state=WorktreeState.UNUSED),
    )

    # 1. Sole-entry fallback repo is included in anchor_repos and fetched/confirmed.
    fetches: list[str] = []
    confirmed: list[str] = []
    monkeypatch.setattr(git_ops, "has_remote", lambda *_a, **_k: True)
    monkeypatch.setattr(git_ops, "fetch", lambda remote, **_k: fetches.append(remote))
    monkeypatch.setattr(tracking, "record_repo_fetch_confirmed", confirmed.append)
    plenty = list_watchdog.ListDeadline(deadline=time.monotonic() + 20.0)
    assert status_cli._cmd_status_fleet(
        argparse.Namespace(json=True, history=False, mux_details=False), deadline=plenty,
    ) == 0
    assert fetches == ["origin"] and confirmed == ["repo"]

    # 2. has_remote() probe timeout before command deadline sets degraded=True, NOT deadline_exceeded.
    emitted.clear()

    def _timeout_remote(*_a: Any, **_k: Any) -> bool:
        raise subprocess.TimeoutExpired(["git", "remote"], 15.0)

    monkeypatch.setattr(git_ops, "has_remote", _timeout_remote)
    assert status_cli._cmd_status_fleet(
        argparse.Namespace(json=True, history=False, mux_details=False), deadline=plenty,
    ) == 0
    assert emitted[0]["degraded"] is True
    assert "deadline_exceeded" not in emitted[0]
