"""The resident freshness sweep fetches only the registered default branch,
without tags."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_worktrees import config, git_ops, session_catalog, tracking


def _sweep_fetch_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repo_config: object,
) -> tuple[str, ...]:
    calls: list[tuple[str, ...]] = []

    def fake_git(*args: str, **_kw: object) -> SimpleNamespace:
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda repo: False)
    monkeypatch.setattr(tracking, "record_repo_fetch_confirmed", lambda repo: None)
    monkeypatch.setattr(config, "load_config", lambda: object())
    monkeypatch.setattr(tracking, "_repo_for_record", lambda config, record: repo_config)
    monkeypatch.setattr(git_ops, "git", fake_git)
    record = SimpleNamespace(repo="owner/repo", worktree_path=str(tmp_path))
    reconciler = session_catalog.ResidentSessionReconciler(record_budget=8, session_budget=8)
    reconciler._maybe_refresh_repo_freshness(record)  # type: ignore[arg-type]
    assert len(calls) == 1
    return calls[0]


def test_sweep_fetches_registered_default_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _sweep_fetch_args(tmp_path, monkeypatch, SimpleNamespace(default_branch="dev")) == (
        "fetch", "--quiet", "--no-tags", "origin", "+refs/heads/dev:refs/remotes/origin/dev",
    )


def test_sweep_falls_back_without_tags_when_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _sweep_fetch_args(tmp_path, monkeypatch, None) == (
        "fetch", "--quiet", "--no-tags", "origin",
    )
