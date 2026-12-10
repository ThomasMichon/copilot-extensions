"""Tests for within-project one-of-N incremental roster publication (cx#2619 M3)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import (
    __main__ as core,
    config as cfg,
    git_ops,
    sessions,
    tracking,
    worktrees_producer as producer,
)
from agent_worktrees.hook_facts_publication import HookFactsPublisher
from agent_worktrees.status_monitor_roster_demand import RosterPublishCadence
from agent_worktrees.worktrees_runtime import WorktreesRuntime


def _make_record(
    wt_root: Path,
    track_dir: Path,
    wid: str,
    *,
    project: str = "demo",
    status: tracking.WorktreeStatus = "active",
    activity: str = "",
    caller_worktree: str | None = None,
    resources: list[tracking.ResourceClaim] | None = None,
    sessions_list: list[tracking.SessionEntry] | None = None,
) -> tracking.WorktreeRecord:
    wt_path = wt_root / wid
    wt_path.mkdir(parents=True, exist_ok=True)
    (wt_path / ".git").write_text("gitdir: /tmp/fake\n", encoding="utf-8")
    rec = tracking.WorktreeRecord(
        worktree_id=wid,
        branch=f"worktree/{wid}",
        worktree_path=str(wt_path),
        repo=project,
        machine="test-host",
        platform="linux",
        status=status,
        started_at="2026-12-10T00:00:00+00:00",
        last_resumed_at="",
        resume_count=0,
        completed_at=None,
        title=f"Title {wid}",
        activity=activity,
        caller_worktree=caller_worktree,
        creation_nonce=f"nonce-{wid}",
        resources=list(resources or []),
        sessions=list(sessions_list) if sessions_list is not None else [],
    )
    yaml_path = track_dir / f"{wid}.yaml"
    tracking.save_record(rec, yaml_path)
    return tracking.load_record(yaml_path)


def _setup_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    project: str = "demo",
) -> tuple[Path, Path, WorktreesRuntime, dict[str, list[str]]]:
    proj_dir = tmp_path / "projects" / project
    track_dir = proj_dir / "worktrees"
    track_dir.mkdir(parents=True, exist_ok=True)
    wt_root = tmp_path / "checkouts"
    wt_root.mkdir(parents=True, exist_ok=True)
    anchor = tmp_path / "anchor"
    anchor.mkdir(parents=True, exist_ok=True)
    session_dir = tmp_path / "session-state"
    session_dir.mkdir(parents=True, exist_ok=True)

    repo_cfg = SimpleNamespace(anchor=str(anchor), default_branch="main", remote="origin")
    fake_cfg = SimpleNamespace(default_repo=repo_cfg, repo_name=project, machine="test-host", platform="linux")

    monkeypatch.setattr(cfg, "project_name", lambda: project)
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_path / "projects" / (name or project))
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: tmp_path / "projects" / (name or project) / "worktrees")
    monkeypatch.setattr(cfg, "load_config", lambda *a, **kw: fake_cfg)
    monkeypatch.setattr(cfg, "detect_platform", lambda: "linux")
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: session_dir)
    monkeypatch.setattr(
        sessions,
        "mux_status_for_display",
        lambda ids: {wid: sessions.MuxInfo(exists=False, clients=0) for wid in ids},
    )

    calls: dict[str, list[str]] = {"classified": [], "scanned": [], "scandir_session_state": []}

    orig_classify = core._classify_records_live
    orig_scan = sessions.scan_sessions_fast
    orig_scandir = os.scandir

    def spy_classify(recs: list[tracking.WorktreeRecord], *a: Any, **kw: Any) -> dict[str, git_ops.WorktreeStateInfo]:
        calls["classified"].extend(r.worktree_id for r in recs)
        return {r.worktree_id: git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNUSED) for r in recs}

    def spy_scan(recs: list[tracking.WorktreeRecord]) -> sessions.SessionContext:
        calls["scanned"].extend(r.worktree_id for r in recs)
        return orig_scan(recs)

    def spy_scandir(path: Any = ".") -> Any:
        if os.path.normpath(str(path)) == os.path.normpath(str(session_dir)):
            calls["scandir_session_state"].append(str(path))
        return orig_scandir(path)

    monkeypatch.setattr(core, "_classify_records_live", spy_classify)
    monkeypatch.setattr(sessions, "scan_sessions_fast", spy_scan)
    monkeypatch.setattr(os, "scandir", spy_scandir)
    # Keep unused variable reference clean for linters.
    _ = orig_classify

    rt = WorktreesRuntime(tmp_path / "projection.db")
    rt.activate()
    return wt_root, track_dir, rt, calls


def test_one_of_n_change_only_classifies_and_scans_changed_record_with_exact_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    n = 120
    recs = [_make_record(wt_root, track_dir, f"wt-{i:04d}") for i in range(n)]

    # Initial full publication populates snapshot and baseline rows.
    assert producer.publish_active_project(rt, allow_incremental=False) == n
    assert len(calls["classified"]) == n
    assert len(calls["scanned"]) == n

    calls["classified"].clear()
    calls["scanned"].clear()
    calls["scandir_session_state"].clear()

    # Mutate 1 of N records on disk and deliver a targeted change event.
    target = recs[42]
    target.activity = "editing one worktree"
    tracking.save_record(target, track_dir / f"{target.worktree_id}.yaml")
    rt.note_changed(target.worktree_path)
    assert rt.take_changed_projects(lambda p: "demo" if p == target.worktree_path else None) == {"demo"}

    before_v2 = {r["id"]: r for r in rt.store.read("demo", contract_version=2)["worktrees"]}
    assert producer.publish_active_project(rt, allow_incremental=True) == n

    # Only the 1 changed record was classified and session-scanned; no session-state sweep ran.
    assert calls["classified"] == [target.worktree_id]
    assert calls["scanned"] == [target.worktree_id]
    assert calls["scandir_session_state"] == []

    after_v2 = {r["id"]: r for r in rt.store.read("demo", contract_version=2)["worktrees"]}
    assert after_v2[target.worktree_id]["activity"] == "editing one worktree"
    assert after_v2[target.worktree_id]["semantic_revision"] > before_v2[target.worktree_id]["semantic_revision"]
    for wid, row in after_v2.items():
        if wid != target.worktree_id:
            assert row["semantic_revision"] == before_v2[wid]["semantic_revision"]

    # Compare against a fresh full publication: exact semantic parity across all N rows.
    rt_full = WorktreesRuntime(tmp_path / "full.db")
    rt_full.activate()
    assert producer.publish_active_project(rt_full, allow_incremental=False) == n
    full_v2 = {r["id"]: r for r in rt_full.store.read("demo", contract_version=2)["worktrees"]}
    assert set(after_v2) == set(full_v2)
    for wid in after_v2:
        a = {k: v for k, v in after_v2[wid].items() if k != "semantic_revision"}
        b = {k: v for k, v in full_v2[wid].items() if k != "semantic_revision"}
        assert a == b, f"semantic mismatch on {wid}"
    rt.shutdown()
    rt_full.shutdown()


def test_incremental_add_and_remove_updates_index_without_touching_unrelated_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    recs = [_make_record(wt_root, track_dir, f"wt-{i:02d}") for i in range(10)]
    assert producer.publish_active_project(rt, allow_incremental=False) == 10

    # Add 1 new worktree.
    calls["classified"].clear()
    calls["scanned"].clear()
    added = _make_record(wt_root, track_dir, "wt-new")
    rt.note_changed(added.worktree_path)
    rt.take_changed_projects(lambda p: "demo" if p == added.worktree_path else None)
    assert producer.publish_active_project(rt, allow_incremental=True) == 11
    assert calls["classified"] == ["wt-new"]
    assert calls["scanned"] == ["wt-new"]
    assert rt.store.read("demo", worktree_id="wt-new")["worktrees"][0]["id"] == "wt-new"

    # Remove 1 existing worktree.
    calls["classified"].clear()
    calls["scanned"].clear()
    gone = recs[3]
    (track_dir / f"{gone.worktree_id}.yaml").unlink()
    rt.note_changed(gone.worktree_path)
    rt.take_changed_projects(lambda p: "demo" if p == gone.worktree_path else None)
    assert producer.publish_active_project(rt, allow_incremental=True) == 10
    assert calls["classified"] == []
    assert calls["scanned"] == []
    assert rt.store.read("demo", worktree_id=gone.worktree_id)["worktrees"] == []
    rt.shutdown()


def test_incremental_delegate_and_claim_dependency_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    host = _make_record(wt_root, track_dir, "host-wt", status="active")
    delegate = _make_record(wt_root, track_dir, "delegate-wt", caller_worktree="host-wt")
    child_claim = _make_record(wt_root, track_dir, "claimed-wt", status="active")
    claim_parent = _make_record(
        wt_root, track_dir, "parent-wt",
        resources=[tracking.ResourceClaim(
            kind="worktree", ref=f"{child_claim.execution_machine}/demo/claimed-wt", state="active",
        )],
    )
    unrelated = [_make_record(wt_root, track_dir, f"other-{i:02d}") for i in range(10)]
    _ = (delegate, claim_parent, unrelated)

    assert producer.publish_active_project(rt, allow_incremental=False) == 14
    initial = {r["id"]: r for r in rt.store.read("demo")["worktrees"]}
    assert initial["delegate-wt"]["delegate_finalizable"] is False

    # 1. Activity-only edit on host must NOT pull delegate into dirty set.
    calls["classified"].clear()
    host.activity = "still working"
    tracking.save_record(host, track_dir / "host-wt.yaml")
    rt.note_changed(host.worktree_path)
    rt.take_changed_projects(lambda p: "demo" if p == host.worktree_path else None)
    assert producer.publish_active_project(rt, allow_incremental=True) == 14
    assert calls["classified"] == ["host-wt"]

    # 2. Finalizing host MUST pull delegate into dirty set and flip delegate_finalizable=True.
    calls["classified"].clear()
    host.status = "finalized"
    tracking.save_record(host, track_dir / "host-wt.yaml")
    rt.note_changed(host.worktree_path)
    rt.take_changed_projects(lambda p: "demo" if p == host.worktree_path else None)
    assert producer.publish_active_project(rt, allow_incremental=True) == 14
    assert sorted(calls["classified"]) == ["delegate-wt", "host-wt"]
    after_finalize = {r["id"]: r for r in rt.store.read("demo")["worktrees"]}
    assert after_finalize["delegate-wt"]["delegate_finalizable"] is True

    # 3. Updating claimed-wt's resources MUST pull parent-wt into dirty set.
    calls["classified"].clear()
    child_claim.resources = [
        tracking.ResourceClaim(kind="pr", ref="owner/repo#99", state="active"),
    ]
    tracking.save_record(child_claim, track_dir / "claimed-wt.yaml")
    rt.note_changed(child_claim.worktree_path)
    rt.take_changed_projects(lambda p: "demo" if p == child_claim.worktree_path else None)
    assert producer.publish_active_project(rt, allow_incremental=True) == 14
    assert sorted(calls["classified"]) == ["claimed-wt", "parent-wt"]
    after_claim = {r["id"]: r for r in rt.store.read("demo")["worktrees"]}
    assert any("99" in str(link) for link in after_claim["parent-wt"].get("claims_links", []))
    rt.shutdown()


def test_untargeted_change_and_backstop_fall_back_to_full_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    for i in range(8):
        _make_record(wt_root, track_dir, f"wt-{i:02d}")
    assert producer.publish_active_project(rt, allow_incremental=False) == 8

    # Untargeted note_changed(None) forces full resweep even with allow_incremental=True.
    calls["classified"].clear()
    rt.note_changed(None)
    assert rt.take_changed_projects(lambda _p: "demo") == {"demo"}
    assert producer.publish_active_project(rt, allow_incremental=True) == 8
    assert len(calls["classified"]) == 8

    # Unknown path in targeted wake also forces full resweep.
    calls["classified"].clear()
    rt.note_changed(str(tmp_path / "unmapped-path"))
    assert rt.take_changed_projects(lambda _p: "demo") == {"demo"}
    assert producer.publish_active_project(rt, allow_incremental=True) == 8
    assert len(calls["classified"]) == 8

    # Explicit allow_incremental=False (periodic backstop) forces full resweep.
    calls["classified"].clear()
    rt.note_changed(str(wt_root / "wt-00"))
    rt.take_changed_projects(lambda _p: "demo")
    assert producer.publish_active_project(rt, allow_incremental=False) == 8
    assert len(calls["classified"]) == 8
    rt.shutdown()


def test_roster_cadence_preserves_periodic_full_backstop_despite_incremental_publishes() -> None:
    now = [100.0]
    cadence = RosterPublishCadence(clock=lambda: now[0])

    # Initial selection at t=100 -> not fresh yet, so incremental is False (runs full).
    assert cadence.select_projects({"alpha"}, set(), set(), interval=15.0) == {"alpha"}
    assert cadence.incremental_allowed("alpha") is False
    cadence.record_published("alpha", full=True)

    # Targeted early wakes at t=104 and t=110 -> incremental is allowed, backstop stays at t=115.
    now[0] = 104.0
    assert cadence.incremental_allowed("alpha") is True
    cadence.record_published("alpha", full=False)
    assert pytest.approx(cadence.wait_seconds({"alpha"}, interval=15.0)) == 11.0

    now[0] = 110.0
    assert cadence.incremental_allowed("alpha") is True
    cadence.record_published("alpha", full=False)
    assert pytest.approx(cadence.wait_seconds({"alpha"}, interval=15.0)) == 5.0

    # At t=115 -> full backstop is due despite incremental publish 5s earlier.
    now[0] = 115.0
    assert cadence.select_projects({"alpha"}, set(), set(), interval=15.0) == {"alpha"}
    assert cadence.incremental_allowed("alpha") is False


def test_hook_facts_publish_incremental_updates_only_changed_and_removed(tmp_path: Path) -> None:
    proj_root = tmp_path / "projects" / "demo"
    (proj_root / "worktrees" / "wt-a").mkdir(parents=True)
    (proj_root / "worktrees" / "wt-b").mkdir(parents=True)
    pub = HookFactsPublisher(tmp_path / "runtime", "a" * 32, project_root=lambda _p: proj_root)
    pub.activate()

    def _row(wid: str, *, live: bool, status: str = "active", rev: int = 1) -> dict[str, Any]:
        return {
            "id": wid,
            "creation_nonce": f"nonce-{wid}",
            "path": str(tmp_path / "wt" / wid),
            "status": status,
            "semantic_revision": rev,
            "live_session_ids": ["sess-1"] if live else [],
            "fact_provenance": {"record": {"quality": "current"}},
        }

    base_proj = {"quality": "current", "generation": "b" * 32, "roster_count": 2}
    pub.publish(
        "demo",
        {"worktrees": [_row("wt-a", live=True), _row("wt-b", live=True)], "projection": base_proj},
    )
    file_a = proj_root / "worktrees" / "wt-a" / "hook-facts" / f"{pub.generation}.json"
    file_b = proj_root / "worktrees" / "wt-b" / "hook-facts" / f"{pub.generation}.json"
    assert file_a.is_file() and file_b.is_file()
    b_stat_before = file_b.stat()

    # Incremental update: wt-a changes status, wt-b is untouched.
    assert pub.publish_incremental(
        "demo",
        {"worktrees": [_row("wt-a", live=True, status="finalized", rev=2)], "projection": base_proj},
    ) is True
    assert json.loads(file_a.read_text(encoding="utf-8"))["facts"]["status"] == "finalized"
    assert file_b.stat().st_mtime_ns == b_stat_before.st_mtime_ns

    # Incremental removal drops wt-a while keeping wt-b intact.
    assert pub.publish_incremental(
        "demo",
        {"worktrees": [], "projection": {**base_proj, "roster_count": 1}},
        removed_ids=("wt-a",),
    ) is True
    assert not file_a.exists()
    assert file_b.is_file()


def test_point_refresh_runs_incrementally_and_issues_matching_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import list_cli, record_liveness_refresh

    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    recs = [_make_record(wt_root, track_dir, f"wt-{i:02d}") for i in range(12)]
    assert producer.publish_active_project(rt, allow_incremental=False) == 12

    target = recs[5]
    monkeypatch.setattr(list_cli, "_refresh_list_record", lambda rec, strict=True: rec)
    monkeypatch.setattr(record_liveness_refresh, "_read", lambda p: tracking.load_record(p))

    req_id = "a" * 32
    first = rt.handle({
        "contract_version": 1, "project": "demo", "worktree_id": target.worktree_id,
        "refresh_id": req_id,
    })
    assert first["ok"] is False and first["error"]["code"] == "unready"

    calls["classified"].clear()
    calls["scanned"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True) == 12
    assert calls["classified"] == [target.worktree_id]
    assert calls["scanned"] == [target.worktree_id]

    second = rt.handle({
        "contract_version": 1, "project": "demo", "worktree_id": target.worktree_id,
        "refresh_id": req_id,
    })
    assert second["ok"] is True
    assert second["point_refresh"]["request_id"] == req_id
    assert second["point_refresh"]["worktree_id"] == target.worktree_id
    rt.shutdown()
