from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_worktrees import __main__ as cli
from agent_worktrees import config as cfg
from agent_worktrees import (
    execution_spaces, finalize, git_ops, reclaim, sessions, tracking, worktree_identity,
)


def test_active_ahp_execution_leg_blocks_finalize(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sessions,
        "worktree_has_live_session",
        lambda _record: False,
    )
    monkeypatch.setattr(
        sessions,
        "has_mux_session",
        lambda _worktree_id: False,
    )
    record = SimpleNamespace(
        worktree_id="host-win-20260903-abcd",
        execution_leg=tracking.ExecutionLegBinding(
            provider="ahp",
            state="active",
            binding_revision=1,
            blob={"session_id": "11111111-1111-1111-1111-111111111111"},
        ),
        session_backend=None,
        session_backend_opaque=False,
        execution_leg_opaque=False,
    )
    assert finalize._has_live_session(cast(tracking.WorktreeRecord, record)) is True


def test_disposed_ahp_execution_leg_does_not_block_finalize(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sessions,
        "worktree_has_live_session",
        lambda _record: False,
    )
    monkeypatch.setattr(
        sessions,
        "has_mux_session",
        lambda _worktree_id: False,
    )
    record = SimpleNamespace(
        worktree_id="host-win-20260903-abcd",
        execution_leg=tracking.ExecutionLegBinding(
            provider="ahp",
            state="disposed",
            binding_revision=1,
            blob={"session_id": "11111111-1111-1111-1111-111111111111"},
        ),
        session_backend=None,
        session_backend_opaque=False,
        execution_leg_opaque=False,
    )
    assert finalize._has_live_session(cast(tracking.WorktreeRecord, record)) is False


def test_opaque_future_backend_blocks_finalize(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sessions,
        "worktree_has_live_session",
        lambda _record: False,
    )
    record = SimpleNamespace(
        worktree_id="host-win-20260903-abcd",
        session_backend=None,
        session_backend_opaque=True,
    )
    assert finalize._has_live_session(cast(tracking.WorktreeRecord, record)) is True


def test_opaque_future_execution_leg_blocks_finalize(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sessions,
        "worktree_has_live_session",
        lambda _record: False,
    )
    record = SimpleNamespace(
        worktree_id="host-win-20260903-abcd",
        execution_leg=None,
        execution_leg_opaque=True,
        session_backend=None,
        session_backend_opaque=False,
    )
    assert finalize._has_live_session(cast(tracking.WorktreeRecord, record)) is True


def test_cleanup_fail_closed_for_both_opaque_hosting_schemas() -> None:
    assert cli._hosted_session_blocks_cleanup(cast(Any, SimpleNamespace(
        session_backend_opaque=True,
        execution_leg_opaque=False,
    )))
    assert cli._hosted_session_blocks_cleanup(cast(Any, SimpleNamespace(
        session_backend_opaque=False,
        execution_leg_opaque=True,
    )))


def _record(tmp_path: Path, *, state: str) -> tracking.WorktreeRecord:
    record = tracking.WorktreeRecord(
        worktree_id="host-win-20260903-abcd",
        branch="worktree/host-win-20260903-abcd",
        worktree_path=str(tmp_path / "worktree"),
        repo="example",
        machine="host",
        platform="windows",
        started_at="2026-09-03T00:00:00+00:00",
        last_resumed_at="2026-09-03T00:00:00+00:00",
        resume_count=0,
        title=None,
        status="finalized",
        completed_at="2026-09-03T00:00:01+00:00",
    )
    record.execution_leg = tracking.ExecutionLegBinding(
        provider="ahp",
        state=state,
        binding_revision=1,
        blob={"session_id": "11111111-1111-1111-1111-111111111111"},
    )
    return record


def _configure_reap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, record: tracking.WorktreeRecord,
) -> Path:
    Path(record.worktree_path).mkdir(parents=True)
    record_path = tmp_path / f"{record.worktree_id}.yaml"
    tracking.save_record(record, record_path)
    repo = SimpleNamespace(
        remote="origin",
        default_branch="main",
        anchor=str(tmp_path),
        worktree_root=str(tmp_path),
    )
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda: SimpleNamespace(default_repo=repo),
    )
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)
    monkeypatch.setattr(git_ops, "has_remote", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        sessions,
        "scan_sessions_fast",
        lambda _records: SimpleNamespace(active_sessions={}, turn_count={}),
    )
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: {})
    monkeypatch.setattr(reclaim, "live_bridge_worktrees", lambda: set())
    # These tests cover the hosted-binding check, which runs after the
    # receiving-side identity fence.
    monkeypatch.setattr(
        execution_spaces, "require_cleanup_identity", lambda *_args: False,
    )
    return record_path


def test_force_cleanup_refuses_active_hosted_binding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    record = _record(tmp_path, state="active")
    record_path = _configure_reap(monkeypatch, tmp_path, record)
    monkeypatch.setattr(
        git_ops,
        "classify_worktree",
        lambda *_args, active_paths, **_kwargs: git_ops.WorktreeStateInfo(
            state=(
                git_ops.WorktreeState.ACTIVE
                if str(tmp_path / "worktree") in active_paths
                else git_ops.WorktreeState.COMPLETED
            )
        ),
    )
    monkeypatch.setattr(
        cli,
        "_reap_worktree",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("must not reap active hosted session")
        ),
    )

    result = cli.reap_one(record.worktree_id, force=True)

    assert record_path.exists()
    assert result["bucket"] == "active"
    assert result["removed"] is False


def test_cleanup_rechecks_hosted_binding_under_finalize_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    record = _record(tmp_path, state="disposed")
    record_path = _configure_reap(monkeypatch, tmp_path, record)
    monkeypatch.setattr(
        git_ops,
        "classify_worktree",
        lambda *_args, **_kwargs: git_ops.WorktreeStateInfo(
            state=git_ops.WorktreeState.COMPLETED
        ),
    )

    class ActivatingLock:
        def __init__(self, _path: Path) -> None:
            pass

        def acquire(self) -> None:
            latest = tracking.load_record(record_path)
            assert latest.execution_leg is not None
            latest.execution_leg.state = "active"
            latest.execution_leg.binding_revision += 1
            tracking.save_record(latest, record_path)

        def release(self) -> None:
            pass

    monkeypatch.setattr(finalize, "FinalizeLock", ActivatingLock)
    monkeypatch.setattr(
        cli,
        "_reap_worktree",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("must recheck before reaping")
        ),
    )

    result = cli.reap_one(record.worktree_id, force=True)

    assert result["bucket"] == "active"
    assert result["removed"] is False
