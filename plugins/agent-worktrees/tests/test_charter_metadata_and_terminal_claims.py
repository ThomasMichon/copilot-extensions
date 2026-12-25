"""Strictly typed tests for structured charter metadata and cached terminal PR claim release."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    __main__ as core,
    charter_metadata,
    obligations,
    pr_observation_persistence,
    terminal_claim_reconcile,
    tracking,
    tracking_claims,
    worktrees_current_rows,
    worktrees_projection,
)
from agent_worktrees.providers.base import PullResult


def _make_record(tracking_dir: Path, worktree_id: str) -> tracking.WorktreeRecord:
    rec = tracking.WorktreeRecord(
        worktree_id=worktree_id,
        branch=f"worktree/{worktree_id}",
        worktree_path=str(tracking_dir / worktree_id),
        repo="example-repo",
        machine="host-a",
        platform="linux",
        started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00",
        resume_count=0,
        title="Example worktree",
        status="active",
        completed_at=None,
    )
    yaml_path = tracking_dir / f"{worktree_id}.yaml"
    tracking.save_record(rec, yaml_path)
    return tracking.load_record(yaml_path)


def test_charter_sidecar_crud_projection_and_non_yaml_namespace(tmp_path: Path) -> None:
    rec = _make_record(tmp_path, "wt-charter-1")
    assert charter_metadata.load_charter_for_record(rec) is None
    assert "charter" not in worktrees_current_rows.selection_row(rec)
    assert "charter" not in core._worktree_to_dict(rec)

    created = charter_metadata.update_charter(
        tmp_path,
        "wt-charter-1",
        charter_kind="completion",
        root_goal="Ship structured charter metadata",
        effort_ref="efforts/active/demo/README.md",
        delivery_bar="live-verified",
    )
    assert created is not None
    assert created.charter_kind == "completion"
    assert created.root_goal == "Ship structured charter metadata"

    # Charter sidecar uses .charter suffix and never enters *.yaml tracking scans.
    sidecar = charter_metadata.charter_path(tmp_path, "wt-charter-1")
    assert sidecar.name == "wt-charter-1.charter"
    assert [p.name for p in tmp_path.glob("*.yaml")] == ["wt-charter-1.yaml"]
    assert [r.worktree_id for r in tracking.list_records(tmp_path)] == ["wt-charter-1"]

    # Partial update preserves omitted fields.
    updated = charter_metadata.update_charter(
        tmp_path,
        "wt-charter-1",
        delivery_bar="merged",
    )
    assert updated is not None
    assert updated.charter_kind == "completion"
    assert updated.root_goal == "Ship structured charter metadata"
    assert updated.effort_ref == "efforts/active/demo/README.md"
    assert updated.delivery_bar == "merged"

    # Both resident projection (materialize + WorktreesProjection) and non-resident
    # shared serialization (_worktree_to_dict) include charter, and materialize reads
    # the sidecar only once (never again in selection_row).
    non_resident: dict[str, Any] = core._worktree_to_dict(rec)
    assert non_resident["charter"]["charter_kind"] == "completion"
    assert non_resident["charter"]["delivery_bar"] == "merged"
    assert "charter" not in worktrees_current_rows.selection_row(rec)

    read_count = 0
    real_load = charter_metadata.load_charter

    def _counting_load(tracking_dir: Path, worktree_id: str) -> charter_metadata.WorktreeCharter | None:
        nonlocal read_count
        read_count += 1
        return real_load(tracking_dir, worktree_id)

    orig_load = charter_metadata.load_charter
    charter_metadata.load_charter = _counting_load
    try:
        rows = worktrees_current_rows.materialize(
            [rec],
            serialize=core._worktree_to_dict,
            observed_at=1.0,
            state_map={},
            mux_map={},
            session_ctx=None,
            bare_orphan_wts=set(),
            bridge_live_wts=set(),
        )
    finally:
        charter_metadata.load_charter = orig_load
    assert read_count == 1

    store = worktrees_projection.WorktreesProjection(tmp_path / "current.sqlite3")
    store.publish("example-repo", rows, observed_at=1.0)
    # Legacy clients (include_charter=False default) do not receive the new field.
    legacy_published = store.read("example-repo")
    assert len(legacy_published["worktrees"]) == 1
    assert "charter" not in legacy_published["worktrees"][0]
    # Charter-capable clients opt in via include_charter=True.
    published = store.read("example-repo", include_charter=True)
    assert len(published["worktrees"]) == 1
    assert published["worktrees"][0]["charter"]["charter_kind"] == "completion"
    assert published["worktrees"][0]["charter"]["delivery_bar"] == "merged"

    # Reserved @anchor ID is allowed while confinement still blocks traversal.
    anchor_charter = charter_metadata.update_charter(
        tmp_path, tracking.ANCHOR_ID, charter_kind="standing", root_goal="Anchor goal"
    )
    assert anchor_charter is not None and anchor_charter.root_goal == "Anchor goal"
    assert charter_metadata.load_charter(tmp_path, tracking.ANCHOR_ID) is not None

    # Corrupt non-UTF-8 sidecar degrades cleanly to None without breaking serialization.
    sidecar.write_bytes(b"\xff\xfe\x00invalid-utf8")
    assert charter_metadata.load_charter(tmp_path, "wt-charter-1") is None
    assert "charter" not in core._worktree_to_dict(rec)

    # Reject invalid charter_kind and path traversal.
    with pytest.raises(ValueError, match="invalid charter_kind"):
        charter_metadata.update_charter(tmp_path, "wt-charter-1", charter_kind="invalid")
    with pytest.raises(ValueError, match="invalid worktree_id"):
        charter_metadata.charter_path(tmp_path, "../escape")

    # Clearing all fields deletes the sidecar cleanly.
    cleared = charter_metadata.update_charter(
        tmp_path,
        "wt-charter-1",
        charter_kind="",
        root_goal="",
        effort_ref="",
        delivery_bar="",
    )
    assert cleared is None
    assert not sidecar.exists()


def test_update_charter_requires_sidecar_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_record(tmp_path, "wt-lock-1")
    seen_require_sidecar: list[bool] = []
    real_lock = tracking._RecordLock

    def _spy_lock(*args: Any, **kwargs: Any) -> Any:
        seen_require_sidecar.append(bool(kwargs.get("require_sidecar", False)))
        return real_lock(*args, **kwargs)

    monkeypatch.setattr(tracking, "_RecordLock", _spy_lock)
    updated = charter_metadata.update_charter(tmp_path, "wt-lock-1", root_goal="Guarded write")
    assert updated is not None
    assert seen_require_sidecar == [True]


def test_release_cached_terminal_pr_claims_uses_allowlist_and_respects_content_contained(
    tmp_path: Path,
) -> None:
    rec = _make_record(tmp_path, "wt-claims-1")
    rec.prs = [
        tracking.PRRecord(
            number=101,
            url="https://github.com/org/repo/pull/101",
            branch="pr/merged-one",
            repo="org/repo",
            state="merged",
            provider_confirmed_terminal=True,
        ),
        tracking.PRRecord(
            number=102,
            url="https://github.com/org/repo/pull/102",
            branch="pr/closed-one",
            repo="org/repo",
            state="closed",
        ),
        tracking.PRRecord(
            number=103,
            url="https://github.com/org/repo/pull/103",
            branch="pr/open-one",
            repo="org/repo",
            state="open",
        ),
        tracking.PRRecord(
            number=104,
            url="https://github.com/org/repo/pull/104",
            branch="pr/unknown-state",
            repo="org/repo",
            state="unexpected_state",
        ),
        tracking.PRRecord(
            number=105,
            url="https://github.com/org/repo/pull/105",
            branch="pr/legacy-or-contained-merged",
            repo="org/repo",
            state="merged",
        ),
    ]
    rec.resources = [
        tracking_claims.ResourceClaim(
            kind="pr", ref="org/repo#101", created_at="2026-01-01T00:00:00", state="active"
        ),
        tracking_claims.ResourceClaim(
            kind="pr",
            ref="https://github.com/org/repo/pull/102",
            created_at="2026-01-01T00:00:00",
            state="at-rest",
        ),
        tracking_claims.ResourceClaim(
            kind="pr", ref="org/repo#103", created_at="2026-01-01T00:00:00", state="active"
        ),
        tracking_claims.ResourceClaim(
            kind="pr", ref="org/repo#104", created_at="2026-01-01T00:00:00", state="active"
        ),
        tracking_claims.ResourceClaim(
            kind="pr", ref="org/repo#105", created_at="2026-01-01T00:00:00", state="active"
        ),
        tracking_claims.ResourceClaim(
            kind="worktree",
            ref="host-a/example-repo/child-1",
            created_at="2026-01-01T00:00:00",
            state="active",
        ),
    ]

    released = terminal_claim_reconcile.release_cached_terminal_pr_claims(rec)
    assert set(released) == {"org/repo#101", "https://github.com/org/repo/pull/102"}
    states = {c.ref: c.state for c in rec.resources}
    assert states["org/repo#101"] == obligations.RELEASED
    assert states["https://github.com/org/repo/pull/102"] == obligations.RELEASED
    assert states["org/repo#103"] == obligations.ACTIVE
    assert states["org/repo#104"] == obligations.ACTIVE
    assert states["org/repo#105"] == obligations.ACTIVE
    assert states["host-a/example-repo/child-1"] == obligations.ACTIVE


def test_persist_observation_preserves_claim_when_open_pr_content_contained(
    tmp_path: Path,
) -> None:
    rec = _make_record(tmp_path, "wt-obs-1")
    pr = tracking.PRRecord(
        number=201,
        url="https://github.com/org/repo/pull/201",
        branch="pr/contained",
        repo="org/repo",
        provider="github",
        state="open",
        head_sha="abc123",
    )
    rec.prs = [pr]
    rec.resources = [
        tracking_claims.ResourceClaim(
            kind="pr",
            ref="https://github.com/org/repo/pull/201",
            created_at="2026-01-01T00:00:00",
            state="active",
        )
    ]
    tracking.save_record(rec, rec.yaml_path)
    loaded = tracking.load_record(rec.yaml_path)
    active = loaded.prs[0]

    pull = PullResult(
        number=201,
        url="https://github.com/org/repo/pull/201",
        state="open",
        merged=False,
        head_ref="pr/contained",
        base_ref="main",
        head_sha="abc123",
    )
    # Provider says open (provider_terminal=False) while containment resolved merged:
    # claim must stay active both immediately and across subsequent cached sweeps.
    pr_observation_persistence.persist_observation(
        loaded, active, state="open", resolved="merged", provider_terminal=False, pull=pull
    )
    reloaded = tracking.load_record(rec.yaml_path)
    assert reloaded.prs[0].state == "merged"
    assert reloaded.prs[0].provider_confirmed_terminal is False
    assert reloaded.resources[0].state == obligations.ACTIVE
    assert terminal_claim_reconcile.release_cached_terminal_pr_claims(reloaded) == []

    # Once the provider confirms termination, provider_confirmed_terminal is set and claim releases.
    pr_observation_persistence.persist_observation(
        reloaded,
        reloaded.prs[0],
        state="merged",
        resolved="merged",
        provider_terminal=True,
        pull=PullResult(
            number=201,
            url="https://github.com/org/repo/pull/201",
            state="merged",
            merged=True,
            head_ref="pr/contained",
            base_ref="main",
            head_sha="abc123",
        ),
    )
    final_rec = tracking.load_record(rec.yaml_path)
    assert final_rec.prs[0].provider_confirmed_terminal is True
    assert final_rec.resources[0].state == obligations.RELEASED


def test_cross_provider_colliding_pr_numbers_do_not_release_other_host_claim(
    tmp_path: Path,
) -> None:
    rec = _make_record(tmp_path, "wt-cross-host")
    rec.prs = [
        tracking.PRRecord(
            number=101,
            url="https://gitea.example/org/repo/pulls/101",
            branch="pr/gitea-closed",
            repo="org/repo",
            provider="gitea",
            state="closed",
        ),
        tracking.PRRecord(
            number=101,
            url="https://github.com/org/repo/pull/101",
            branch="pr/github-open",
            repo="org/repo",
            provider="github",
            state="open",
        ),
    ]
    rec.resources = [
        tracking_claims.ResourceClaim(
            kind="pr",
            ref="https://gitea.example/org/repo/pulls/101",
            created_at="2026-01-01T00:00:00",
            state="active",
        ),
        tracking_claims.ResourceClaim(
            kind="pr",
            ref="org/repo#101",
            created_at="2026-01-01T00:00:00",
            state="active",
        ),
        tracking_claims.ResourceClaim(
            kind="pr",
            ref="#101",
            created_at="2026-01-01T00:00:00",
            state="active",
        ),
    ]

    released = terminal_claim_reconcile.release_cached_terminal_pr_claims(rec)
    assert released == ["https://gitea.example/org/repo/pulls/101"]
    states = {c.ref: c.state for c in rec.resources}
    assert states["https://gitea.example/org/repo/pulls/101"] == obligations.RELEASED
    assert states["org/repo#101"] == obligations.ACTIVE
    assert states["#101"] == obligations.ACTIVE


def test_charter_batch_scope_skips_missing_sidecars_and_loads_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    charter_metadata.update_charter(
        tmp_path,
        "wt-present",
        charter_kind="standing",
        root_goal="Stay fast",
    )
    orig_charter_path = charter_metadata.charter_path
    path_calls: list[str] = []

    def tracking_charter_path(tracking_dir: Path, worktree_id: str) -> Path:
        path_calls.append(worktree_id)
        return orig_charter_path(tracking_dir, worktree_id)

    monkeypatch.setattr(charter_metadata, "charter_path", tracking_charter_path)
    with charter_metadata.charter_batch_scope():
        for i in range(5):
            assert charter_metadata.load_charter(tmp_path, f"wt-missing-{i}") is None
        loaded = charter_metadata.load_charter(tmp_path, "wt-present")
    assert loaded is not None and loaded.root_goal == "Stay fast"
    assert path_calls == ["wt-present"]

    # Case-insensitive filesystem matching even under POSIX identity normcase (e.g. macOS APFS).
    import os

    monkeypatch.setattr(os.path, "normcase", lambda p: p)
    (tmp_path / "WT-CASE.CHARTER").write_text("charter_kind: standing\nroot_goal: Case match\n", encoding="utf-8")
    orig_resolve = charter_metadata.charter_path
    monkeypatch.setattr(
        charter_metadata, "charter_path",
        lambda d, wid: tmp_path / "WT-CASE.CHARTER" if wid == "wt-case" else orig_resolve(d, wid),
    )
    with charter_metadata.charter_batch_scope():
        case_loaded = charter_metadata.load_charter(tmp_path, "wt-case")
    assert case_loaded is not None and case_loaded.root_goal == "Case match"


def test_materialize_small_batch_skips_charter_dir_scandir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from agent_worktrees import worktrees_current_rows

    rec = _make_record(tmp_path, "wt-single")
    rec._loaded_from = tmp_path / "wt-single.yaml"
    tracking_root = tmp_path.resolve()
    scandir_calls = 0
    orig_scandir = os.scandir

    def counting_scandir(path: Any = ".") -> Any:
        nonlocal scandir_calls
        if Path(path).resolve() == tracking_root:
            scandir_calls += 1
        return orig_scandir(path)

    monkeypatch.setattr(os, "scandir", counting_scandir)

    def serialize(record: Any, **_kwargs: Any) -> dict[str, Any]:
        row: dict[str, Any] = {"id": record.worktree_id}
        charter_metadata.attach_charter(row, record)
        return row

    # Single-record incremental batch stays O(1) without enumerating tracking_dir.
    worktrees_current_rows.materialize(
        [rec], serialize=serialize, observed_at=1.0, state_map={}, mux_map={},
        session_ctx=None, bare_orphan_wts=frozenset(), bridge_live_wts=frozenset(),
    )
    assert scandir_calls == 0

    # Large batch (>= threshold) scans tracking_dir once across all records.
    many = [_make_record(tmp_path, f"wt-many-{i}") for i in range(worktrees_current_rows._CHARTER_BATCH_THRESHOLD)]
    for item in many:
        item._loaded_from = tmp_path / f"{item.worktree_id}.yaml"
    worktrees_current_rows.materialize(
        many, serialize=serialize, observed_at=2.0, state_map={}, mux_map={},
        session_ctx=None, bare_orphan_wts=frozenset(), bridge_live_wts=frozenset(),
    )
    assert scandir_calls == 1


def test_active_pr_uses_index_order_without_quadratic_scan(tmp_path: Path) -> None:
    rec = _make_record(tmp_path, "wt-prs")
    # Equal timestamps and duplicate values resolve deterministically to the last entry,
    # preferring non-terminal over terminal.
    rec.prs = [
        tracking.PRRecord(number=1, branch="b1", state="merged", opened_at="2026-01-01T00:00:00"),
        tracking.PRRecord(number=2, branch="b2", state="open", opened_at=""),
        tracking.PRRecord(number=3, branch="b3", state="open", opened_at=""),
        tracking.PRRecord(number=4, branch="b4", state="merged", opened_at="2026-12-31T00:00:00"),
    ]
    chosen = rec.active_pr()
    assert chosen is not None and chosen.number == 3

    rec.prs = [
        tracking.PRRecord(number=10, branch="m1", state="merged", opened_at="2026-05-01T00:00:00"),
        tracking.PRRecord(number=11, branch="m2", state="closed", opened_at="2026-05-01T00:00:00"),
    ]
    chosen_term = rec.active_pr()
    assert chosen_term is not None and chosen_term.number == 11

