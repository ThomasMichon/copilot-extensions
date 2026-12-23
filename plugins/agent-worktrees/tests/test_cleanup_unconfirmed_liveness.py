"""Regression tests distinguishing unconfirmed liveness from observed active use."""

from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    __main__ as cli,
    config as cfg,
    disposition_history,
    execution_spaces,
    git_ops,
    session_liveness,
    sessions,
    tracking,
    worktree_status_compute,
)
from _cleanup_revalidation_helpers import (
    _REAL_BUILD_ACTIVE_PATHS,
    CleanupHarness,
    S,
    info,
    make_record,
    session_ctx,
)


@pytest.mark.parametrize("force", [False, True])
def test_reap_one_unknown_bound_liveness_reports_liveness_unknown_not_active(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, force: bool,
) -> None:
    harness = CleanupHarness(monkeypatch, tmp_path)
    monkeypatch.setattr(execution_spaces, "require_cleanup_identity", lambda *_a, **_k: False)
    rec = make_record(tmp_path, status="finalized")
    path = harness.seed(rec)
    norm = harness.norm(rec.worktree_path)
    unknown_ctx = sessions.SessionContext(
        unavailable_paths={norm},
        unavailable_reasons={norm: ["Registered session process observation is unavailable"]},
    )
    harness.set_session_contexts([session_ctx(), unknown_ctx])
    monkeypatch.setattr(cli, "_build_active_paths", _REAL_BUILD_ACTIVE_PATHS)
    harness.set_classifier(info(S.UNUSED), info(S.UNUSED))
    result = harness.run_reap_one(force=force)
    assert result["removed"] is False and result["bucket"] == "liveness-unknown"
    assert "became active" not in result["reason"]
    assert "bound-session liveness is unconfirmed (not observed active)" in result["reason"]
    assert "Registered session process observation is unavailable" in result["reason"]
    assert "list --worktree-id wt1 --refresh --json" in result["reason"]
    assert "worktree-status-bundle --worktree wt1 --force-refresh --json" in result["reason"]
    assert harness.reaped == []
    assert path.exists()


def test_reap_one_positive_active_takes_precedence_over_unavailable_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    harness = CleanupHarness(monkeypatch, tmp_path)
    monkeypatch.setattr(execution_spaces, "require_cleanup_identity", lambda *_a, **_k: False)
    rec = make_record(tmp_path, status="finalized")
    harness.seed(rec)
    norm = harness.norm(rec.worktree_path)
    mixed_ctx = sessions.SessionContext(
        active_sessions={norm: ["live-sid"]},
        unavailable_paths={norm},
        unavailable_reasons={norm: ["Registered session process observation is unavailable"]},
    )
    harness.set_session_contexts([session_ctx(), mixed_ctx])
    monkeypatch.setattr(cli, "_build_active_paths", _REAL_BUILD_ACTIVE_PATHS)
    harness.set_classifier(info(S.UNUSED), info(S.UNUSED))
    result = harness.run_reap_one()
    assert result["removed"] is False and result["bucket"] == "active"
    assert result["reason"] == "worktree became active since the initial scan"
    assert harness.reaped == []


def test_batch_cleanup_unknown_bound_liveness_reports_unconfirmed_not_active(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    harness = CleanupHarness(monkeypatch, tmp_path)
    rec = make_record(tmp_path, status="finalized")
    harness.seed(rec)
    norm = harness.norm(rec.worktree_path)
    unknown_ctx = sessions.SessionContext(
        unavailable_paths={norm},
        unavailable_reasons={norm: ["Registered session locks could not be observed"]},
    )
    harness.set_session_contexts([unknown_ctx, unknown_ctx])
    monkeypatch.setattr(cli, "_build_active_paths", lambda *_a, **_k: {norm})
    harness.set_classifier(info(S.UNUSED), info(S.UNUSED))
    harness.run_batch(clean=True)
    out = capsys.readouterr()
    combined = out.out + out.err
    assert "bound-session liveness is unconfirmed (not observed active)" in combined
    assert "Registered session locks could not be observed" in combined
    assert "active Copilot session in use" not in combined
    assert harness.reaped == []


def test_scan_sessions_fast_captures_exact_unavailable_observation_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    rec = make_record(tmp_path, status="finalized")
    sid = "11111111-1111-4111-8111-111111111102"
    state_dir = tmp_path / "session-state"
    entry = state_dir / sid
    entry.mkdir(parents=True)
    (entry / "inuse.12345.lock").touch()
    (entry / "workspace.yaml").write_text(
        json.dumps({"cwd": rec.worktree_path}), encoding="utf-8",
    )
    rec.sessions = [tracking.SessionEntry(session_id=sid, started_at="")]
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)
    monkeypatch.setattr(session_liveness, "lock_pid_state", lambda *_a, **_k: None)

    ctx = sessions.scan_sessions_fast([rec])
    norm = sessions._normalize_path(rec.worktree_path)
    assert norm in ctx.unavailable_paths
    assert ctx.unavailable_reasons[norm] == [
        "Registered session process observation is unavailable"
    ]


def test_worktree_status_compute_surfaces_unavailable_liveness_observations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    project = "iso-proj"
    tracking_dir = tmp_path / project / "worktrees"
    tracking_dir.mkdir(parents=True)
    wt_path = tmp_path / "wt1"
    wt_path.mkdir()
    record = make_record(tmp_path, wt_id="wt1", status="finalized", path_name="wt1")
    record.mux_live = False
    record.bound_live = None
    tracking.save_record(record, tracking_dir / "wt1.yaml")

    repo = types.SimpleNamespace(anchor=str(tmp_path), remote="origin", default_branch="main")
    fake_cfg = types.SimpleNamespace(default_repo=repo)
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_path / (name or project))
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: fake_cfg)
    monkeypatch.setattr(git_ops, "has_remote", lambda *_a, **_k: False)
    monkeypatch.setattr(
        git_ops,
        "classify_worktree",
        lambda *_a, **_k: git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED),
    )
    monkeypatch.setattr(disposition_history, "read", lambda *_a, **_k: [])
    monkeypatch.setattr(
        sessions,
        "verify_worktree_active",
        lambda _rec: sessions.LiveVerdict(
            active=False,
            mux_live=False,
            source="none",
            probes_ok=False,
            mux_probe_ok=True,
            bound_probe_ok=False,
            unavailable_observations=["Registered session process observation is unavailable"],
        ),
    )

    bundle: dict[str, Any] = worktree_status_compute.compute(project, "wt1")
    fact = bundle["facts"]["liveness"]
    assert fact["confirmed"] is False
    assert fact["value"] == {"mux_live": False, "bound_live": None}
    assert fact["unavailable"] == ["Registered session process observation is unavailable"]
