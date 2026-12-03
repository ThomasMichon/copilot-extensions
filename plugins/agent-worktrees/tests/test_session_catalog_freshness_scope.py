"""Resident freshness sweep: only active worktrees demand a per-repo fetch.

Finalized, archived and completed records used to trigger the resident
monitor's `git fetch` on every cooldown window even when no worktree of the
repo was active. On-demand callers (`status`, `sync`, closure descriptors)
still refresh a stale ledger themselves.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import config as cfg
from agent_worktrees import git_ops, installer, session_catalog, sessions, tracking


def _record(
    worktree_id: str, path: Path, repo: str, status: tracking.WorktreeStatus,
) -> tracking.WorktreeRecord:
    return tracking.WorktreeRecord(
        worktree_id=worktree_id,
        branch=f"worktree/{worktree_id}",
        worktree_path=str(path),
        repo=repo,
        machine="test",
        platform="windows",
        started_at="2026-06-01T10:00:00",
        last_resumed_at="2026-06-01T10:00:00",
        resume_count=0,
        title=None,
        status=status,
        completed_at=None,
        sessions=[],
        head_session=None,
    )


def _sweep_fetches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, records: list[tracking.WorktreeRecord],
) -> list[str]:
    tracking_dir = tmp_path / "tracking"
    state_dir = tmp_path / "sessions"
    tracking_dir.mkdir()
    state_dir.mkdir()
    for record in records:
        Path(record.worktree_path).mkdir()
        tracking.save_record(record, tracking_dir / f"{record.worktree_id}.yaml")
    monkeypatch.setattr(
        installer, "read_projects_registry", lambda: {"projects": {"project-a": {}}})
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tracking_dir)
    monkeypatch.setattr(cfg, "detect_platform", lambda: "windows")
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)
    monkeypatch.setattr(sessions, "worktree_has_live_session", lambda record: False)
    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda repo: False)
    monkeypatch.setattr(tracking, "record_repo_fetch_confirmed", lambda repo: None)
    fetched_from: list[str] = []

    def fake_git(*args: str, **kwargs: Any) -> SimpleNamespace:
        assert args[0] == "fetch"
        fetched_from.append(str(kwargs.get("cwd")))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(git_ops, "git", fake_git)
    session_catalog.ResidentSessionReconciler(record_budget=8, session_budget=8).step()
    return fetched_from


@pytest.mark.parametrize("status", ["finalized", "archived", "completed"])
def test_inactive_records_never_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: tracking.WorktreeStatus,
) -> None:
    record = _record("wt-a", tmp_path / "wt-a", "owner/repo", status)

    assert _sweep_fetches(tmp_path, monkeypatch, [record]) == []


def test_only_repos_with_an_active_worktree_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [
        _record("wt-done", tmp_path / "wt-done", "owner/idle", "finalized"),
        _record("wt-live", tmp_path / "wt-live", "owner/busy", "active"),
        _record("wt-old", tmp_path / "wt-old", "owner/busy", "finalized"),
    ]

    assert _sweep_fetches(tmp_path, monkeypatch, records) == [str(tmp_path / "wt-live")]



def test_fresh_ledger_does_not_start_a_new_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _record("wt-live", tmp_path / "wt-live", "owner/busy", "active")
    fetched_from = _sweep_fetches(tmp_path, monkeypatch, [record])
    assert len(fetched_from) == 1
    fresh = {"value": True}
    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda repo: fresh["value"])
    now = {"value": 1000.0}
    monkeypatch.setattr(
        "agent_worktrees.session_catalog.time.monotonic", lambda: now["value"])
    reconciler = session_catalog.ResidentSessionReconciler(record_budget=8, session_budget=8)

    reconciler.step()
    fresh["value"] = False
    now["value"] += 10.0
    reconciler.step()

    assert len(fetched_from) == 2
