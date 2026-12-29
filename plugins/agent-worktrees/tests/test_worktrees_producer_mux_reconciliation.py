"""Regression tests for current-roster mux reconciliation against stale ManagedMuxCache entries."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import __main__ as core
from agent_worktrees import (
    config as cfg,
    git_ops,
    mux_link,
    reclaim,
    sessions,
    tracking,
    worktrees_producer as producer,
)
from agent_worktrees.mux_list_result import MuxObservationUnavailable
from agent_worktrees.worktrees_runtime import WorktreesRuntime


def _make_record(
    worktree_id: str,
    checkout: Path,
    *,
    status: tracking.WorktreeStatus = "finalized",
    mux_live: bool | None = True,
    mux_live_at: str | None = "2026-12-09T04:00:00",
) -> tracking.WorktreeRecord:
    return tracking.WorktreeRecord(
        worktree_id=worktree_id,
        branch=f"worktree/{worktree_id}",
        worktree_path=str(checkout),
        repo="project",
        machine="m",
        platform=cfg.detect_platform(),
        status=status,
        started_at="2026-12-09T03:00:00",
        last_resumed_at="2026-12-09T03:30:00",
        resume_count=0,
        title="Retained worktree",
        completed_at="2026-12-09T03:55:00" if status == "finalized" else None,
        mux_live=mux_live,
        mux_live_at=mux_live_at,
    )


def _setup_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    records: list[tracking.WorktreeRecord],
    mux_provider: Any,
    *,
    git_state: git_ops.WorktreeState = git_ops.WorktreeState.COMPLETED,
) -> WorktreesRuntime:
    project_dir = tmp_path / "project"
    (project_dir / "worktrees").mkdir(parents=True, exist_ok=True)
    for rec in records:
        if rec.worktree_path:
            checkout = Path(rec.worktree_path)
            (checkout / ".git").mkdir(parents=True, exist_ok=True)
            # Keep an ignored artifact in the checkout to prove retention is preserved.
            (checkout / ".ignored-artifact").write_text("retained\n", encoding="utf-8")
        tracking.save_record(rec, project_dir / "worktrees" / f"{rec.worktree_id}.yaml")
    (project_dir / "config.yaml").write_text(
        json.dumps({"repos": {"project": {"anchor": str(tmp_path)}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg, "project_name", lambda: "project")
    monkeypatch.setattr(cfg, "project_dir", lambda _p=None: project_dir)
    monkeypatch.setattr(cfg, "tracking_dir", lambda _p=None: project_dir / "worktrees")
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda *a, **k: SimpleNamespace(
            default_repo=SimpleNamespace(anchor=str(tmp_path), remote="origin", default_branch="main"),
        ),
    )
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda _: sessions.SessionContext())
    monkeypatch.setattr(sessions, "mux_status_for_display", mux_provider)
    monkeypatch.setattr(
        core,
        "_classify_records_live",
        lambda recs, *_a, **_k: {
            rec.worktree_id: git_ops.WorktreeStateInfo(state=git_state) for rec in recs
        },
    )
    monkeypatch.setattr(reclaim, "bare_orphan_worktree_ids", lambda: set())
    monkeypatch.setattr(reclaim, "live_bridge_worktrees", lambda: set())
    owner = WorktreesRuntime(tmp_path / "current.sqlite3")
    owner.activate()
    return owner


def _seed_managed_mux(
    cache: mux_link.ManagedMuxCache,
    worktree_id: str,
    checkout: Path,
    *,
    mux_session: str,
    live: bool = True,
    attached_clients: int = 1,
    mapping_revision: int = 1,
) -> None:
    result = cache.apply_observation({
        "project": "project",
        "worktree_id": worktree_id,
        "worktree_path": str(checkout),
        "mux_session": mux_session,
        "session_incarnation": "$1:100",
        "panes": [{"pane_id": "%1", "role": "copilot", "live": live}],
        "live": live,
        "attached_clients": attached_clients,
        "mapping_revision": mapping_revision,
        "observed_at": time.time(),
    })
    assert result["applied"] is True


def test_confirmed_absent_standard_mux_is_not_overridden_by_fresh_managed_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stopped, finalized retained worktree must report mux_session=False even when
    ManagedMuxCache still holds a fresh live=True entry for wt-<id>."""
    checkout = tmp_path / "stopped-wt"
    record = _make_record("stopped-wt", checkout, status="finalized")
    owner = _setup_runtime(
        tmp_path,
        monkeypatch,
        [record],
        lambda ids: {wid: sessions.MuxInfo(exists=False, clients=0) for wid in ids},
    )
    cache = mux_link.ManagedMuxCache()
    _seed_managed_mux(
        cache,
        "stopped-wt",
        checkout,
        mux_session=sessions.mux_session_name("stopped-wt"),
        live=True,
        attached_clients=1,
    )
    try:
        assert producer.publish_active_project(owner, managed_mux_cache=cache) == 1
        row = owner.handle({
            "contract_version": 1,
            "project": "project",
            "worktree_id": "stopped-wt",
            "include_missing": True,
        })["worktrees"][0]
        assert row["status"] == "finalized"
        assert row["state"] == "completed"
        assert row["mux_session"] is False
        assert row["mux_clients"] == 0
        assert row["mux_attached"] is False
        assert row["fact_provenance"]["mux"]["quality"] == "current"
        assert (checkout / ".ignored-artifact").is_file()
    finally:
        owner.shutdown()


def test_incremental_publish_clears_mux_presence_after_stop_and_finalize_despite_stale_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Incremental publication must mark a finalized row dirty and clear mux_session once
    native observation confirms wt-<id> exited, without waiting for ManagedMuxCache TTL."""
    checkout = tmp_path / "stopped-inc"
    record = _make_record("stopped-inc", checkout, status="active")
    mux_live = [True]
    owner = _setup_runtime(
        tmp_path,
        monkeypatch,
        [record],
        lambda ids: {
            wid: sessions.MuxInfo(exists=mux_live[0], clients=1 if mux_live[0] else 0)
            for wid in ids
        },
    )
    cache = mux_link.ManagedMuxCache()
    _seed_managed_mux(
        cache,
        "stopped-inc",
        checkout,
        mux_session=sessions.mux_session_name("stopped-inc"),
        live=True,
        attached_clients=1,
    )
    try:
        # Initial full publication while session is live.
        assert producer.publish_active_project(owner, managed_mux_cache=cache) == 1
        live_row = owner.handle({
            "contract_version": 1,
            "project": "project",
            "worktree_id": "stopped-inc",
            "include_missing": True,
        })["worktrees"][0]
        assert live_row["mux_session"] is True
        assert live_row["mux_clients"] == 1
        assert live_row["mux_attached"] is True

        # Session stops and worktree finalizes, while ManagedMuxCache still holds live=True.
        mux_live[0] = False
        record.status = "finalized"
        record.completed_at = "2026-12-09T04:01:00"
        tracking.save_record(record, tmp_path / "project" / "worktrees" / "stopped-inc.yaml")

        assert producer.publish_active_project(
            owner,
            managed_mux_cache=cache,
            allow_incremental=True,
            sweep_mode="active",
        ) == 1
        stopped_row = owner.handle({
            "contract_version": 1,
            "project": "project",
            "worktree_id": "stopped-inc",
            "include_missing": True,
        })["worktrees"][0]
        assert stopped_row["status"] == "finalized"
        assert stopped_row["state"] == "completed"
        assert stopped_row["mux_session"] is False
        assert stopped_row["mux_clients"] == 0
        assert stopped_row["mux_attached"] is False
        assert stopped_row["fact_provenance"]["mux"]["quality"] == "current"
        assert (checkout / ".ignored-artifact").is_file()
    finally:
        owner.shutdown()


def test_confirmed_present_standard_mux_keeps_fresh_native_client_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When native observation confirms wt-<id> is live with 0 clients, stale cached
    attached_clients from ManagedMuxCache must not overwrite the fresh native count."""
    checkout = tmp_path / "live-wt"
    record = _make_record("live-wt", checkout, status="active")
    owner = _setup_runtime(
        tmp_path,
        monkeypatch,
        [record],
        lambda ids: {wid: sessions.MuxInfo(exists=True, clients=0) for wid in ids},
        git_state=git_ops.WorktreeState.ACTIVE,
    )
    cache = mux_link.ManagedMuxCache()
    _seed_managed_mux(
        cache,
        "live-wt",
        checkout,
        mux_session=sessions.mux_session_name("live-wt"),
        live=True,
        attached_clients=2,
    )
    try:
        assert producer.publish_active_project(owner, managed_mux_cache=cache) == 1
        row = owner.handle({
            "contract_version": 1,
            "project": "project",
            "worktree_id": "live-wt",
        })["worktrees"][0]
        assert row["mux_session"] is True
        assert row["mux_clients"] == 0
        assert row["mux_attached"] is False
        assert row["fact_provenance"]["mux"]["quality"] == "current"
    finally:
        owner.shutdown()


@pytest.mark.parametrize("mode", ["row-unobserved", "batch-unavailable"])
def test_unavailable_mux_observation_stays_unavailable_despite_fresh_managed_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    """Unavailable native mux observation must report unavailable provenance rather than
    fabricating a false positive from ManagedMuxCache or a false negative."""
    checkout = tmp_path / "unobs-wt"
    record = _make_record(
        "unobs-wt",
        checkout,
        status="finalized",
        mux_live=True,
        mux_live_at="2026-12-09T03:59:00",
    )

    def mux_provider(ids: list[str]) -> dict[str, sessions.MuxInfo]:
        if mode == "batch-unavailable":
            raise MuxObservationUnavailable("native observation unavailable")
        return {wid: sessions.MuxInfo(observed=False) for wid in ids}

    owner = _setup_runtime(tmp_path, monkeypatch, [record], mux_provider)
    cache = mux_link.ManagedMuxCache()
    _seed_managed_mux(
        cache,
        "unobs-wt",
        checkout,
        mux_session=sessions.mux_session_name("unobs-wt"),
        live=True,
        attached_clients=1,
    )
    try:
        assert producer.publish_active_project(owner, managed_mux_cache=cache) == 1
        row = owner.handle({
            "contract_version": 1,
            "project": "project",
            "worktree_id": "unobs-wt",
            "include_missing": True,
        })["worktrees"][0]
        assert "mux_session" not in row
        assert "mux_clients" not in row
        assert row["fact_provenance"]["mux"] == {"quality": "unavailable", "observed_at": None}
        assert row["mux_last_known"] == {
            "present": True,
            "observed_at": "2026-12-09T03:59:00",
        }
    finally:
        owner.shutdown()


def test_custom_named_managed_mux_session_still_overlays_when_standard_name_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Distinct custom-named Manager sessions (mux_session != wt-<id>) remain visible
    via fresh ManagedMuxCache until tombstoned."""
    checkout = tmp_path / "custom-wt"
    record = _make_record("custom-wt", checkout, status="active")
    owner = _setup_runtime(
        tmp_path,
        monkeypatch,
        [record],
        lambda ids: {wid: sessions.MuxInfo(exists=False, clients=0) for wid in ids},
    )
    cache = mux_link.ManagedMuxCache()
    _seed_managed_mux(
        cache,
        "custom-wt",
        checkout,
        mux_session="managed-custom",
        live=True,
        attached_clients=2,
        mapping_revision=1,
    )
    try:
        assert producer.publish_active_project(owner, managed_mux_cache=cache) == 1
        row = owner.handle({
            "contract_version": 1,
            "project": "project",
            "worktree_id": "custom-wt",
        })["worktrees"][0]
        assert row["mux_session"] is True
        assert row["mux_clients"] == 2
        assert row["mux_attached"] is True

        _seed_managed_mux(
            cache,
            "custom-wt",
            checkout,
            mux_session="managed-custom",
            live=False,
            attached_clients=0,
            mapping_revision=2,
        )
        assert producer.publish_active_project(owner, managed_mux_cache=cache) == 1
        tombstoned = owner.handle({
            "contract_version": 1,
            "project": "project",
            "worktree_id": "custom-wt",
        })["worktrees"][0]
        assert tombstoned["mux_session"] is False
        assert tombstoned["mux_clients"] == 0
        assert tombstoned["mux_attached"] is False
    finally:
        owner.shutdown()


def test_dot_sanitized_worktree_id_matches_standard_mux_session_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Standard mux session matching uses sessions.mux_session_name ('.' -> '_')."""
    checkout = tmp_path / "release.1"
    record = _make_record("release.1", checkout, status="finalized")
    owner = _setup_runtime(
        tmp_path,
        monkeypatch,
        [record],
        lambda ids: {wid: sessions.MuxInfo(exists=False, clients=0) for wid in ids},
    )
    cache = mux_link.ManagedMuxCache()
    _seed_managed_mux(
        cache,
        "release.1",
        checkout,
        mux_session="wt-release_1",
        live=True,
        attached_clients=1,
    )
    try:
        assert producer.publish_active_project(owner, managed_mux_cache=cache) == 1
        row = owner.handle({
            "contract_version": 1,
            "project": "project",
            "worktree_id": "release.1",
            "include_missing": True,
        })["worktrees"][0]
        assert row["mux_session"] is False
        assert row["mux_clients"] == 0
        assert row["mux_attached"] is False
        assert row["fact_provenance"]["mux"]["quality"] == "current"
    finally:
        owner.shutdown()
