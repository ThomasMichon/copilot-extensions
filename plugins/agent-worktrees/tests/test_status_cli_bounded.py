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
