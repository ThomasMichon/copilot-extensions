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

    # Updating or removing @anchor must be skipped cleanly without withdrawing unrelated live facts.
    assert pub.publish_incremental(
        "demo",
        {"worktrees": [_row("@anchor", live=True, rev=3)], "projection": base_proj},
        removed_ids=("@anchor",),
    ) is True
    assert pub.error is None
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


def test_controller_relation_head_change_refreshes_controller_only_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    ctrl = _make_record(
        wt_root, track_dir, "ctrl-wt",
        sessions_list=[tracking.SessionEntry(session_id="sess-old", started_at="2026-12-10T00:00:00+00:00")],
    )
    ctrl.head_session = "sess-old"
    tracking.save_record(ctrl, track_dir / "ctrl-wt.yaml")

    child = _make_record(wt_root, track_dir, "ctrl-child")
    child.controller_revision = 1
    child.controllers = [
        tracking.ControllerRelation(
            kind="worktree",
            source="explicit",
            relation_revision=1,
            created_at="2026-12-10T00:00:00+00:00",
            controller_ref=f"{ctrl.execution_machine}/demo/ctrl-wt",
            controller_session_id="sess-old",
        ),
    ]
    tracking.save_record(child, track_dir / "ctrl-child.yaml")
    for i in range(8):
        _make_record(wt_root, track_dir, f"other-{i:02d}")

    assert producer.publish_active_project(rt, allow_incremental=False) == 10
    calls["classified"].clear()

    # Rotate controller head session -> child linked only via ControllerRelation must refresh.
    ctrl.sessions = [
        tracking.SessionEntry(
            session_id="sess-old", started_at="2026-12-10T00:00:00+00:00",
            ended_at="2026-12-10T01:00:00+00:00",
        ),
        tracking.SessionEntry(session_id="sess-new", started_at="2026-12-10T01:00:01+00:00"),
    ]
    ctrl.head_session = "sess-new"
    tracking.save_record(ctrl, track_dir / "ctrl-wt.yaml")
    rt.note_changed(ctrl.worktree_path)
    rt.take_changed_projects(lambda p: "demo" if p == ctrl.worktree_path else None)

    assert producer.publish_active_project(rt, allow_incremental=True) == 10
    assert sorted(calls["classified"]) == ["ctrl-child", "ctrl-wt"]

    rt_full = WorktreesRuntime(tmp_path / "full-ctrl.db")
    rt_full.activate()
    assert producer.publish_active_project(rt_full, allow_incremental=False) == 10
    inc_child = rt.store.read("demo", worktree_id="ctrl-child", contract_version=2)["worktrees"][0]
    full_child = rt_full.store.read("demo", worktree_id="ctrl-child", contract_version=2)["worktrees"][0]
    inc_child.pop("semantic_revision", None)
    full_child.pop("semantic_revision", None)
    assert inc_child == full_child
    rt.shutdown()
    rt_full.shutdown()


def test_three_level_claim_chain_propagates_invalidation_to_root_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    leaf = _make_record(wt_root, track_dir, "chain-c")
    mid = _make_record(
        wt_root, track_dir, "chain-b",
        resources=[tracking.ResourceClaim(
            kind="worktree", ref=f"{leaf.execution_machine}/demo/chain-c", state="active",
        )],
    )
    root = _make_record(
        wt_root, track_dir, "chain-a",
        resources=[tracking.ResourceClaim(
            kind="worktree", ref=f"{mid.execution_machine}/demo/chain-b", state="active",
        )],
    )
    _ = root
    for i in range(8):
        _make_record(wt_root, track_dir, f"unrelated-{i:02d}")

    assert producer.publish_active_project(rt, allow_incremental=False) == 11
    calls["classified"].clear()

    # Mutate only leaf C's PR claim; B's YAML is untouched, yet A must refresh too.
    leaf.resources = [tracking.ResourceClaim(kind="pr", ref="owner/repo#777", state="active")]
    tracking.save_record(leaf, track_dir / "chain-c.yaml")
    rt.note_changed(leaf.worktree_path)
    rt.take_changed_projects(lambda p: "demo" if p == leaf.worktree_path else None)

    assert producer.publish_active_project(rt, allow_incremental=True) == 11
    assert sorted(calls["classified"]) == ["chain-a", "chain-b", "chain-c"]

    rt_full = WorktreesRuntime(tmp_path / "full-chain.db")
    rt_full.activate()
    assert producer.publish_active_project(rt_full, allow_incremental=False) == 11
    inc_a = rt.store.read("demo", worktree_id="chain-a", contract_version=2)["worktrees"][0]
    full_a = rt_full.store.read("demo", worktree_id="chain-a", contract_version=2)["worktrees"][0]
    assert any("777" in str(link) for link in inc_a.get("claims_links", []))
    inc_a.pop("semantic_revision", None)
    full_a.pop("semantic_revision", None)
    assert inc_a == full_a
    rt.shutdown()
    rt_full.shutdown()


def test_multiple_bridge_locks_keep_worktree_live_until_last_lock_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import locks

    wt_root, track_dir, rt, _calls = _setup_project(tmp_path, monkeypatch)
    _make_record(wt_root, track_dir, "wt-bridge")
    other = _make_record(wt_root, track_dir, "wt-other")
    for i in range(6):
        _make_record(wt_root, track_dir, f"pad-{i:02d}")

    state_dir = sessions._session_state_dir()
    lock1 = state_dir / "bridge-s1" / "bridge.lock"
    lock2 = state_dir / "bridge-s2" / "bridge.lock"
    for lp in (lock1, lock2):
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text(json.dumps({"pid": 99999, "worktree_id": "wt-bridge"}), encoding="utf-8")
    monkeypatch.setattr(locks, "lock_is_live", lambda data: bool(data and data.get("pid") == 99999))

    assert producer.publish_active_project(rt, allow_incremental=False) == 8
    assert rt.store.read("demo", worktree_id="wt-bridge")["worktrees"][0].get("session_bridge_live") is True

    # Removing one lock must NOT clear liveness while the second lock stays live.
    lock1.unlink()
    rt.note_changed(other.worktree_path)
    rt.take_changed_projects(lambda p: "demo" if p == other.worktree_path else None)
    assert producer.publish_active_project(rt, allow_incremental=True) == 8
    assert rt.store.read("demo", worktree_id="wt-bridge")["worktrees"][0].get("session_bridge_live") is True

    # Removing the final lock clears liveness on the next incremental wake.
    lock2.unlink()
    rt.note_changed(other.worktree_path)
    rt.take_changed_projects(lambda p: "demo" if p == other.worktree_path else None)
    assert producer.publish_active_project(rt, allow_incremental=True) == 8
    assert not rt.store.read("demo", worktree_id="wt-bridge")["worktrees"][0].get("session_bridge_live")
    rt.shutdown()


def test_unregistered_bare_orphan_session_preserved_across_incremental_wakes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import reclaim, reclaim_binding

    wt_root, track_dir, rt, _calls = _setup_project(tmp_path, monkeypatch)
    wt_bare = _make_record(wt_root, track_dir, "wt-bare", sessions_list=[])
    other = _make_record(wt_root, track_dir, "wt-other")
    for i in range(6):
        _make_record(wt_root, track_dir, f"pad-{i:02d}")

    state_dir = sessions._session_state_dir()
    unreg_dir = state_dir / "unreg-sess-1"
    unreg_dir.mkdir(parents=True, exist_ok=True)
    lock_file = unreg_dir / "inuse.88888.lock"
    lock_file.write_text("", encoding="utf-8")

    monkeypatch.setattr(reclaim, "build_process_table", lambda: {88888: {"pid": 88888, "ppid": 1}})
    monkeypatch.setattr(reclaim, "descendants_of", lambda pid, table: set())

    def fake_resolve(*, session_ids: Any = None, worktree_id: str | None = None, **kw: Any) -> list[dict[str, Any]]:
        if not lock_file.exists():
            return []
        if session_ids is not None and "unreg-sess-1" not in set(session_ids):
            return []
        if worktree_id is not None and worktree_id != "wt-bare":
            return []
        return [{
            "session_id": "unreg-sess-1",
            "pid": 88888,
            "start_time": 1.0,
            "cwd": wt_bare.worktree_path,
            "worktree_id": "wt-bare",
            "homing": "bare",
        }]

    monkeypatch.setattr(reclaim, "resolve_bound_copilots", fake_resolve)
    monkeypatch.setattr(reclaim_binding, "resolve_bound_copilots", fake_resolve)

    assert producer.publish_active_project(rt, allow_incremental=False) == 8
    assert rt.store.read("demo", worktree_id="wt-bare")["worktrees"][0].get("session_bare_orphan") is True

    # Unrelated incremental wake must preserve the unregistered live bare orphan.
    rt.note_changed(other.worktree_path)
    rt.take_changed_projects(lambda p: "demo" if p == other.worktree_path else None)
    assert producer.publish_active_project(rt, allow_incremental=True) == 8
    assert rt.store.read("demo", worktree_id="wt-bare")["worktrees"][0].get("session_bare_orphan") is True

    # Once the unregistered session lock exits, the next incremental wake clears it.
    lock_file.unlink()
    rt.note_changed(other.worktree_path)
    rt.take_changed_projects(lambda p: "demo" if p == other.worktree_path else None)
    assert producer.publish_active_project(rt, allow_incremental=True) == 8
    assert not rt.store.read("demo", worktree_id="wt-bare")["worktrees"][0].get("session_bare_orphan")
    rt.shutdown()


def test_deleting_finalized_caller_clears_delegate_finalizable_to_match_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    host = _make_record(wt_root, track_dir, "host-done", status="finalized")
    _make_record(wt_root, track_dir, "child-del", caller_worktree="host-done")
    for i in range(6):
        _make_record(wt_root, track_dir, f"other-{i:02d}")

    assert producer.publish_active_project(rt, allow_incremental=False) == 8
    before = rt.store.read("demo", worktree_id="child-del")["worktrees"][0]
    assert before["caller_state"]["state"] == "resolved"
    assert before["delegate_finalizable"] is True

    # Delete the finalized caller record; incremental publish must not read it from snapshot.rows.
    calls["classified"].clear()
    (track_dir / "host-done.yaml").unlink()
    rt.note_changed(host.worktree_path)
    rt.take_changed_projects(lambda p: "demo" if p == host.worktree_path else None)
    assert producer.publish_active_project(rt, allow_incremental=True) == 7
    assert calls["classified"] == ["child-del"]

    rt_full = WorktreesRuntime(tmp_path / "full-del.db")
    rt_full.activate()
    assert producer.publish_active_project(rt_full, allow_incremental=False) == 7
    inc_del = rt.store.read("demo", worktree_id="child-del", contract_version=2)["worktrees"][0]
    full_del = rt_full.store.read("demo", worktree_id="child-del", contract_version=2)["worktrees"][0]
    assert inc_del["caller_state"]["state"] == "unresolved"
    assert inc_del["delegate_finalizable"] is False
    inc_del.pop("semantic_revision", None)
    full_del.pop("semantic_revision", None)
    assert inc_del == full_del
    rt.shutdown()
    rt_full.shutdown()


def test_owner_resume_and_liveness_timestamp_refresh_invalidates_owner_ref_dependents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    owner = _make_record(wt_root, track_dir, "owner-wt", status="active")
    owner.started_at = "2020-01-01T00:00:00+00:00"
    tracking.save_record(owner, track_dir / "owner-wt.yaml")

    owned = _make_record(wt_root, track_dir, "owned-wt", status="active")
    owned.owner_ref = f"{owner.execution_machine}/demo/owner-wt"
    tracking.save_record(owned, track_dir / "owned-wt.yaml")
    for i in range(6):
        _make_record(wt_root, track_dir, f"pad-{i:02d}")

    assert producer.publish_active_project(rt, allow_incremental=False) == 8

    # Resume owner (updates last_resumed_at without changing status) -> owned-wt must refresh.
    calls["classified"].clear()
    owner.last_resumed_at = "2026-12-10T09:00:00+00:00"
    tracking.save_record(owner, track_dir / "owner-wt.yaml")
    rt.note_changed(owner.worktree_path)
    rt.take_changed_projects(lambda p: "demo" if p == owner.worktree_path else None)
    assert producer.publish_active_project(rt, allow_incremental=True) == 8
    assert sorted(calls["classified"]) == ["owned-wt", "owner-wt"]

    # Timestamp-only bound_live_at refresh -> owned-wt must refresh too.
    calls["classified"].clear()
    owner.bound_live = True
    owner.bound_live_at = "2026-12-10T09:05:00+00:00"
    tracking.save_record(owner, track_dir / "owner-wt.yaml")
    rt.note_changed(owner.worktree_path)
    rt.take_changed_projects(lambda p: "demo" if p == owner.worktree_path else None)
    assert producer.publish_active_project(rt, allow_incremental=True) == 8
    assert sorted(calls["classified"]) == ["owned-wt", "owner-wt"]

    rt_full = WorktreesRuntime(tmp_path / "full-owner.db")
    rt_full.activate()
    assert producer.publish_active_project(rt_full, allow_incremental=False) == 8
    inc_owned = rt.store.read("demo", worktree_id="owned-wt", contract_version=2)["worktrees"][0]
    full_owned = rt_full.store.read("demo", worktree_id="owned-wt", contract_version=2)["worktrees"][0]
    inc_owned.pop("semantic_revision", None)
    full_owned.pop("semantic_revision", None)
    assert inc_owned == full_owned
    rt.shutdown()
    rt_full.shutdown()


def test_newly_created_unregistered_bridge_lock_detected_on_targeted_wake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import locks

    wt_root, track_dir, rt, _calls = _setup_project(tmp_path, monkeypatch)
    wt_bridge = _make_record(wt_root, track_dir, "wt-bridge", sessions_list=[])
    for i in range(6):
        _make_record(wt_root, track_dir, f"pad-{i:02d}")

    monkeypatch.setattr(locks, "lock_is_live", lambda data: bool(data and data.get("pid") == 77777))
    assert producer.publish_active_project(rt, allow_incremental=False) == 7
    assert not rt.store.read("demo", worktree_id="wt-bridge")["worktrees"][0].get("session_bridge_live")

    # Create a new unregistered session dir carrying bridge.lock after initial snapshot.
    state_dir = sessions._session_state_dir()
    lock_path = state_dir / "unreg-bridge-new" / "bridge.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(json.dumps({"pid": 77777, "worktree_id": "wt-bridge"}), encoding="utf-8")
    # Ensure directory mtime visibly advances even on coarse filesystem clocks.
    st = state_dir.stat()
    os.utime(state_dir, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    rt.note_changed(wt_bridge.worktree_path)
    rt.take_changed_projects(lambda p: "demo" if p == wt_bridge.worktree_path else None)
    assert producer.publish_active_project(rt, allow_incremental=True) == 7
    assert rt.store.read("demo", worktree_id="wt-bridge")["worktrees"][0].get("session_bridge_live") is True
    rt.shutdown()


def test_multiple_retained_bare_orphans_share_single_resolve_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import reclaim, reclaim_binding

    wt_root, track_dir, rt, _calls = _setup_project(tmp_path, monkeypatch)
    wt1 = _make_record(wt_root, track_dir, "wt-bare-1", sessions_list=[])
    wt2 = _make_record(wt_root, track_dir, "wt-bare-2", sessions_list=[])
    other = _make_record(wt_root, track_dir, "wt-other")
    for i in range(6):
        _make_record(wt_root, track_dir, f"pad-{i:02d}")

    state_dir = sessions._session_state_dir()
    for sid, pid in (("unreg-1", 88801), ("unreg-2", 88802)):
        sdir = state_dir / sid
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / f"inuse.{pid}.lock").write_text("", encoding="utf-8")

    monkeypatch.setattr(
        reclaim, "build_process_table",
        lambda: {88801: {"pid": 88801, "ppid": 1}, 88802: {"pid": 88802, "ppid": 1}},
    )
    monkeypatch.setattr(reclaim, "descendants_of", lambda pid, table: set())

    resolve_calls: list[Any] = []

    def fake_resolve(*, session_ids: Any = None, **kw: Any) -> list[dict[str, Any]]:
        resolve_calls.append(tuple(session_ids) if session_ids is not None else None)
        all_findings = [
            {
                "session_id": "unreg-1", "pid": 88801, "start_time": 1.0,
                "cwd": wt1.worktree_path, "worktree_id": "wt-bare-1", "homing": "bare",
            },
            {
                "session_id": "unreg-2", "pid": 88802, "start_time": 1.0,
                "cwd": wt2.worktree_path, "worktree_id": "wt-bare-2", "homing": "bare",
            },
        ]
        if session_ids is None:
            return all_findings
        wanted = set(session_ids)
        return [f for f in all_findings if f["session_id"] in wanted]

    monkeypatch.setattr(reclaim, "resolve_bound_copilots", fake_resolve)
    monkeypatch.setattr(reclaim_binding, "resolve_bound_copilots", fake_resolve)

    assert producer.publish_active_project(rt, allow_incremental=False) == 9
    resolve_calls.clear()

    # Unrelated targeted wake must batch BOTH retained orphans into ONE resolve_bound_copilots call.
    rt.note_changed(other.worktree_path)
    rt.take_changed_projects(lambda p: "demo" if p == other.worktree_path else None)
    assert producer.publish_active_project(rt, allow_incremental=True) == 9
    assert len(resolve_calls) == 1
    assert set(resolve_calls[0]) == {"unreg-1", "unreg-2"}
    assert rt.store.read("demo", worktree_id="wt-bare-1")["worktrees"][0].get("session_bare_orphan") is True
    assert rt.store.read("demo", worktree_id="wt-bare-2")["worktrees"][0].get("session_bare_orphan") is True
    rt.shutdown()


def test_wake_without_targets_or_refreshes_falls_back_to_full_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    for i in range(8):
        _make_record(wt_root, track_dir, f"wt-{i:02d}")
    assert producer.publish_active_project(rt, allow_incremental=False) == 8

    # Even when allow_incremental=True (backstop not due), an epoch invalidation / wake
    # with no bounded changed paths and no pending point refreshes must run a full publish.
    calls["classified"].clear()
    rt.invalidate_publication("demo")
    assert producer.publish_active_project(rt, allow_incremental=True) == 8
    assert len(calls["classified"]) == 8
    assert rt.last_publish_was_incremental("demo") is False
    rt.shutdown()


def test_fallback_full_publication_resets_cadence_backstop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    recs = [_make_record(wt_root, track_dir, f"wt-{i:02d}") for i in range(8)]
    clock = [100.0]
    cadence = RosterPublishCadence(clock=lambda: clock[0], min_change_interval=5.0)

    def _run_pub() -> int:
        return cadence.publish_active(
            lambda: producer.publish_active_project(
                rt, allow_incremental=cadence.incremental_allowed("demo"),
            ),
            was_incremental=rt.last_publish_was_incremental,
        )

    assert cadence.select_projects({"demo"}, set(), {}, interval=30.0) == {"demo"}
    assert _run_pub() == 8
    assert rt.last_publish_was_incremental("demo") is False

    # Targeted incremental publish at t=110 keeps full backstop anchored at t=100 (due at t=130).
    clock[0] = 110.0
    rt.note_changed(recs[2].worktree_path)
    changed = rt.take_changed_projects(
        lambda p: "demo" if p == recs[2].worktree_path else None,
        deferred=cadence.deferred_projects(),
    )
    assert cadence.select_projects({"demo"}, changed, {}, interval=30.0) == {"demo"}
    calls["classified"].clear()
    assert _run_pub() == 8
    assert calls["classified"] == ["wt-02"]
    assert rt.last_publish_was_incremental("demo") is True
    assert cadence.wait_seconds({"demo"}, interval=30.0) == pytest.approx(20.0)

    # Untargeted change at t=120 falls back to a full publish and resets the full backstop to t=150.
    clock[0] = 120.0
    rt.note_changed(None)
    changed = rt.take_changed_projects(lambda _p: None, deferred=cadence.deferred_projects())
    assert cadence.select_projects({"demo"}, changed, {}, interval=30.0) == {"demo"}
    calls["classified"].clear()
    assert _run_pub() == 8
    assert len(calls["classified"]) == 8
    assert rt.last_publish_was_incremental("demo") is False
    assert cadence.wait_seconds({"demo"}, interval=30.0) == pytest.approx(30.0)
    clock[0] = 135.0
    assert cadence.select_projects({"demo"}, set(), {}, interval=30.0) == set()
    rt.shutdown()


def test_mid_sweep_targeted_note_changed_stays_incremental_on_followup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    recs = [_make_record(wt_root, track_dir, f"wt-{i:02d}") for i in range(10)]
    resolver = lambda p: "demo" if str(p).startswith(str(wt_root)) else None
    rt.set_project_resolver(resolver)

    # Initial full baseline.
    assert producer.publish_active_project(rt, allow_incremental=False) == 10

    # Mutate wt-01 and inject a mid-sweep targeted change to wt-05 during the publish.
    recs[1].activity = "first edit"
    tracking.save_record(recs[1], track_dir / "wt-01.yaml")
    rt.note_changed(recs[1].worktree_path)
    assert rt.take_changed_projects(resolver) == {"demo"}

    injected = False

    def _inject_mid_sweep(_project: str, _records: list[tracking.WorktreeRecord]) -> None:
        nonlocal injected
        if not injected:
            injected = True
            recs[5].activity = "concurrent edit"
            tracking.save_record(recs[5], track_dir / "wt-05.yaml")
            rt.note_changed(recs[5].worktree_path)

    calls["classified"].clear()
    assert producer.publish_active_project(
        rt, allow_incremental=True, observe_records=_inject_mid_sweep,
    ) == 10
    assert calls["classified"] == ["wt-01"]

    # Follow-up sweep must stay 1-of-N incremental for wt-05 (not fall back to all 10 records).
    assert rt.take_changed_projects(resolver) == {"demo"}
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True) == 10
    assert calls["classified"] == ["wt-05"]
    assert rt.last_publish_was_incremental("demo") is True
    assert rt.store.read("demo", worktree_id="wt-05")["worktrees"][0]["activity"] == "concurrent edit"
    rt.shutdown()


def test_non_roster_wakes_during_throttle_cooldown_preserve_incremental_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    recs = [_make_record(wt_root, track_dir, f"wt-{i:02d}") for i in range(10)]
    resolver = lambda p: "demo" if str(p).startswith(str(wt_root)) else None
    clock = [100.0]
    cadence = RosterPublishCadence(clock=lambda: clock[0], min_change_interval=5.0)

    assert cadence.select_projects({"demo"}, set(), {}, interval=30.0) == {"demo"}
    assert cadence.publish_active(
        lambda: producer.publish_active_project(rt, allow_incremental=False),
        was_incremental=rt.last_publish_was_incremental,
    ) == 10

    # Targeted change arrives inside the 5s throttle window and is deferred.
    clock[0] = 101.0
    recs[4].activity = "deferred edit"
    tracking.save_record(recs[4], track_dir / "wt-04.yaml")
    rt.note_changed(recs[4].worktree_path)
    changed = rt.take_changed_projects(resolver, deferred=cadence.deferred_projects())
    assert cadence.select_projects({"demo"}, changed, {}, interval=30.0) == set()
    assert "demo" in cadence.deferred_projects()

    # Five unrelated non-roster wakes arrive inside the cooldown; targets must NOT expire.
    for tick in (101.5, 102.0, 102.5, 103.0, 104.0):
        clock[0] = tick
        changed = rt.take_changed_projects(resolver, deferred=cadence.deferred_projects())
        assert cadence.select_projects({"demo"}, changed, {}, interval=30.0) == set()

    # Cooldown elapses at t=105.0 -> runs 1-of-N incremental for wt-04 (not full 10-row fallback).
    clock[0] = 105.0
    changed = rt.take_changed_projects(resolver, deferred=cadence.deferred_projects())
    assert cadence.select_projects({"demo"}, changed, {}, interval=30.0) == {"demo"}
    calls["classified"].clear()
    assert cadence.publish_active(
        lambda: producer.publish_active_project(
            rt, allow_incremental=cadence.incremental_allowed("demo"),
        ),
        was_incremental=rt.last_publish_was_incremental,
    ) == 10
    assert calls["classified"] == ["wt-04"]
    assert rt.last_publish_was_incremental("demo") is True
    rt.shutdown()


def test_handoff_wake_resolves_uniquely_to_incremental_and_falls_back_when_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    recs = [_make_record(wt_root, track_dir, f"wt-{i:02d}") for i in range(10)]
    resolver = lambda p: "demo" if str(p).startswith(str(wt_root)) else None
    rt.set_project_resolver(resolver)

    assert producer.publish_active_project(rt, allow_incremental=False) == 10

    # Known worktree_id in snapshot -> 1-of-N incremental publish.
    recs[3].activity = "handoff pending"
    tracking.save_record(recs[3], track_dir / "wt-03.yaml")
    rt.note_handoff_wake("wt-03")
    assert rt.take_changed_projects(resolver) == {"demo"}
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True) == 10
    assert calls["classified"] == ["wt-03"]
    assert rt.last_publish_was_incremental("demo") is True

    # Unknown worktree_id -> safe untargeted fallback publishes the project.
    rt.note_handoff_wake("wt-never-seen")
    assert rt.take_changed_projects(resolver) == {"demo"}
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True) == 10
    assert len(calls["classified"]) == 10
    assert rt.last_publish_was_incremental("demo") is False
    rt.shutdown()


def test_tool_mutation_between_sweeps_refreshes_only_affected_worktree_excluding_siblings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    recs = [_make_record(wt_root, track_dir, f"wt-{i:02d}") for i in range(10)]
    resolver = lambda p: "demo" if str(p).startswith(str(wt_root)) else None
    rt.set_project_resolver(resolver)

    clock = [100.0]
    cadence = RosterPublishCadence(clock=lambda: clock[0], min_change_interval=5.0)
    external = {"demo", "sibling"}

    # Both projects publish their initial baseline at t=100.
    assert cadence.select_projects(external, set(), {}, interval=30.0) == {"demo", "sibling"}
    assert cadence.publish_active(
        lambda: producer.publish_active_project(rt, allow_incremental=False),
        was_incremental=rt.last_publish_was_incremental,
    ) == 10
    cadence.record_published("sibling", now=100.0, full=True)

    # 1. Targeted file edit inside wt-02 between sweeps refreshes ONLY wt-02 (1-of-N)
    #    and excludes fresh sibling project.
    clock[0] = 106.0
    edited_file = str(Path(recs[2].worktree_path) / "src" / "app.py")
    rt.invalidate_targets([edited_file], fallback_cwd=recs[2].worktree_path)
    changed = rt.take_changed_projects(resolver, deferred=cadence.deferred_projects())
    assert changed == {"demo"}
    assert cadence.select_projects(external, changed, {}, interval=30.0) == {"demo"}
    calls["classified"].clear()
    assert cadence.publish_active(
        lambda: producer.publish_active_project(
            rt, allow_incremental=cadence.incremental_allowed("demo"),
        ),
        was_incremental=rt.last_publish_was_incremental,
    ) == 10
    assert calls["classified"] == ["wt-02"]
    assert rt.last_publish_was_incremental("demo") is True

    # 2. Unknown-scope shell mutation (targets=None) inside wt-07 refreshes ONLY wt-07
    #    via fallback_cwd without fanning out to sibling or forcing a full demo sweep.
    clock[0] = 112.0
    rt.invalidate_targets(None, fallback_cwd=recs[7].worktree_path)
    changed = rt.take_changed_projects(resolver, deferred=cadence.deferred_projects())
    assert changed == {"demo"}
    assert cadence.select_projects(external, changed, {}, interval=30.0) == {"demo"}
    calls["classified"].clear()
    assert cadence.publish_active(
        lambda: producer.publish_active_project(
            rt, allow_incremental=cadence.incremental_allowed("demo"),
        ),
        was_incremental=rt.last_publish_was_incremental,
    ) == 10
    assert calls["classified"] == ["wt-07"]
    assert rt.last_publish_was_incremental("demo") is True
    rt.shutdown()


def test_cold_observation_selection_after_fresh_publish_wakes_only_affected_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    for i in range(10):
        _make_record(wt_root, track_dir, f"wt-{i:02d}")
    resolver = lambda p: "demo" if str(p).startswith(str(wt_root)) else None
    rt.set_project_resolver(resolver)

    clock = [100.0]
    cadence = RosterPublishCadence(clock=lambda: clock[0], min_change_interval=5.0)
    external = {"demo", "sibling"}

    # Initial full baseline at t=100 for both projects.
    assert cadence.select_projects(external, set(), {}, interval=30.0) == {"demo", "sibling"}
    assert cadence.publish_active(
        lambda: producer.publish_active_project(rt, allow_incremental=False),
        was_incremental=rt.last_publish_was_incremental,
    ) == 10
    cadence.record_published("sibling", now=100.0, full=True)

    # Immediately after publication (inside both throttle and backstop), a cold
    # observation selection for (demo, wt-04) returns unready and queues a
    # prompt 1-of-N refresh for demo without dragging sibling.
    from agent_worktrees import owner_observation_contract as obs_contract

    clock[0] = 100.2
    obs_req = {
        "contract_version": obs_contract.VERSION,
        "project": "demo",
        "worktree_id": "wt-04",
        "expected_head_session_id": None,
        "after_cursor": None,
    }
    first_reply = rt.observation_read(obs_req)
    assert first_reply["type"] == "error"
    assert first_reply["error"]["code"] == "unready"

    changed = rt.take_changed_projects(resolver, deferred=cadence.deferred_projects())
    pending = rt.pending_refresh_ids()
    assert pending == {"demo": {"unready:wt-04"}}
    assert cadence.select_projects(external, changed, pending, interval=30.0) == {"demo"}

    calls["classified"].clear()
    assert cadence.publish_active(
        lambda: producer.publish_active_project(
            rt, allow_incremental=cadence.incremental_allowed("demo"),
        ),
        was_incremental=rt.last_publish_was_incremental,
    ) == 10
    assert calls["classified"] == ["wt-04"]
    assert rt.last_publish_was_incremental("demo") is True
    assert rt.pending_refresh_ids() == {}

    second_reply = rt.observation_read(obs_req)
    assert second_reply["type"] != "error"
    rt.shutdown()


def test_tool_mutation_through_symlink_alias_matches_snapshot_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    recs = [_make_record(wt_root, track_dir, f"wt-{i:02d}") for i in range(10)]
    alias_root = tmp_path / "symlink-checkouts"
    try:
        alias_root.symlink_to(wt_root, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable in this test environment")
    alias_wt2 = alias_root / "wt-02"
    resolver = lambda p: "demo" if (str(p).startswith(str(wt_root)) or str(p).startswith(str(alias_root))) else None
    rt.set_project_resolver(resolver)

    clock = [100.0]
    cadence = RosterPublishCadence(clock=lambda: clock[0], min_change_interval=5.0)
    external = {"demo", "sibling"}

    assert cadence.select_projects(external, set(), {}, interval=30.0) == {"demo", "sibling"}
    assert cadence.publish_active(
        lambda: producer.publish_active_project(rt, allow_incremental=False),
        was_incremental=rt.last_publish_was_incremental,
    ) == 10
    cadence.record_published("sibling", now=100.0, full=True)

    # 1. Targeted file edit through a symlink alias refreshes ONLY wt-02 (1-of-N).
    clock[0] = 106.0
    rt.invalidate_targets([str(alias_wt2 / "src" / "app.py")], fallback_cwd=str(alias_wt2))
    changed = rt.take_changed_projects(resolver, deferred=cadence.deferred_projects())
    assert cadence.select_projects(external, changed, rt.pending_refresh_ids(), interval=30.0) == {"demo"}
    calls["classified"].clear()
    assert cadence.publish_active(
        lambda: producer.publish_active_project(
            rt, allow_incremental=cadence.incremental_allowed("demo"),
        ),
        was_incremental=rt.last_publish_was_incremental,
    ) == 10
    assert calls["classified"] == ["wt-02"]
    assert rt.last_publish_was_incremental("demo") is True

    # 2. Unknown-scope shell command (targets=None) with symlinked fallback_cwd
    #    also refreshes ONLY wt-02 (1-of-N) and excludes sibling.
    clock[0] = 112.0
    rt.invalidate_targets(None, fallback_cwd=str(alias_wt2))
    changed = rt.take_changed_projects(resolver, deferred=cadence.deferred_projects())
    assert cadence.select_projects(external, changed, rt.pending_refresh_ids(), interval=30.0) == {"demo"}
    calls["classified"].clear()
    assert cadence.publish_active(
        lambda: producer.publish_active_project(
            rt, allow_incremental=cadence.incremental_allowed("demo"),
        ),
        was_incremental=rt.last_publish_was_incremental,
    ) == 10
    assert calls["classified"] == ["wt-02"]
    assert rt.last_publish_was_incremental("demo") is True
    _ = recs
    rt.shutdown()


def test_repeated_missing_observation_reads_across_empty_cycles_respect_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import owner_observation_contract as obs_contract

    wt_root, track_dir, rt, _calls = _setup_project(tmp_path, monkeypatch)
    for i in range(6):
        _make_record(wt_root, track_dir, f"wt-{i:02d}")
    resolver = lambda p: "demo" if str(p).startswith(str(wt_root)) else None
    rt.set_project_resolver(resolver)

    clock = [100.0]
    cadence = RosterPublishCadence(clock=lambda: clock[0], min_change_interval=5.0)
    external = {"demo", "sibling"}

    assert cadence.select_projects(external, set(), {}, interval=30.0) == {"demo", "sibling"}
    assert cadence.publish_active(
        lambda: producer.publish_active_project(rt, allow_incremental=False),
        was_incremental=rt.last_publish_was_incremental,
    ) == 6
    cadence.record_published("sibling", now=100.0, full=True)

    # First read of a missing worktree triggers one prompt publish for demo only.
    clock[0] = 100.2
    missing_req = {
        "contract_version": obs_contract.VERSION,
        "project": "demo",
        "worktree_id": "wt-does-not-exist",
        "expected_head_session_id": None,
        "after_cursor": None,
    }
    first = rt.observation_read(missing_req)
    assert first["type"] == "error"
    assert first["error"]["code"] == "unready"

    changed = rt.take_changed_projects(resolver, deferred=cadence.deferred_projects())
    assert cadence.select_projects(external, changed, rt.pending_refresh_ids(), interval=30.0) == {"demo"}
    assert cadence.publish_active(
        lambda: producer.publish_active_project(
            rt, allow_incremental=cadence.incremental_allowed("demo"),
        ),
        was_incremental=rt.last_publish_was_incremental,
    ) == 6
    assert rt.pending_refresh_ids() == {}

    # Intervening empty-pending sweep cycle.
    clock[0] = 100.5
    assert cadence.select_projects(external, set(), rt.pending_refresh_ids(), interval=30.0) == set()

    # Repeated read of the still-missing worktree inside min_change_interval must NOT
    # re-emit a fresh refresh token or bypass cooldown.
    clock[0] = 101.0
    second = rt.observation_read(missing_req)
    assert second["type"] == "error"
    assert rt.pending_refresh_ids() == {}
    changed = rt.take_changed_projects(resolver, deferred=cadence.deferred_projects())
    assert cadence.select_projects(external, changed, rt.pending_refresh_ids(), interval=30.0) == set()

    # Once min_change_interval elapses, the deferred retry runs for demo only.
    clock[0] = 105.2
    changed = rt.take_changed_projects(resolver, deferred=cadence.deferred_projects())
    assert cadence.select_projects(external, changed, rt.pending_refresh_ids(), interval=30.0) == {"demo"}
    rt.shutdown()


def test_repeated_symlink_alias_mutations_avoid_fleet_realpath_scans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_root, track_dir, rt, calls = _setup_project(tmp_path, monkeypatch)
    for i in range(10):
        _make_record(wt_root, track_dir, f"wt-{i:02d}")
    alias_root = tmp_path / "cached-alias-checkouts"
    try:
        alias_root.symlink_to(wt_root, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable in this test environment")
    alias_wt2 = alias_root / "wt-02"
    resolver = lambda p: "demo" if (str(p).startswith(str(wt_root)) or str(p).startswith(str(alias_root))) else None
    rt.set_project_resolver(resolver)

    # Initial publish populates SnapshotRootIndex canonical roots off state_lock.
    assert producer.publish_active_project(rt, allow_incremental=False) == 10

    orig_realpath = os.path.realpath
    realpath_calls: list[str] = []

    def counting_realpath(p: Any, *a: Any, **kw: Any) -> Any:
        realpath_calls.append(str(p))
        return orig_realpath(p, *a, **kw)

    monkeypatch.setattr(os.path, "realpath", counting_realpath)

    # Five repeated mutations through the same symlink alias must resolve realpath
    # at most once (for the candidate only, never re-scanning all 10 published roots).
    target_file = str(alias_wt2 / "src" / "app.py")
    for _ in range(5):
        rt.invalidate_targets([target_file], fallback_cwd=str(alias_wt2))
    assert len(realpath_calls) == 1

    # Next incremental sweep still updates only wt-02.
    assert rt.take_changed_projects(resolver) == {"demo"}
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True) == 10
    assert calls["classified"] == ["wt-02"]
    assert rt.last_publish_was_incremental("demo") is True

    # Retarget the symlink from wt-02 to wt-05: a full publication invalidates the
    # alias cache off state_lock so the next mutation routes to wt-05 with at most
    # 1 realpath() call (never a fleet scan), and repeats stay cached at 0 calls.
    single_alias = tmp_path / "active-alias"
    single_alias.symlink_to(wt_root / "wt-02", target_is_directory=True)
    retarget_file = str(single_alias / "src" / "app.py")
    realpath_calls.clear()
    rt.invalidate_targets([retarget_file], fallback_cwd=str(single_alias))
    assert len(realpath_calls) == 1
    assert rt.take_changed_projects(resolver) == {"demo"}
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True) == 10
    assert calls["classified"] == ["wt-02"]

    single_alias.unlink()
    single_alias.symlink_to(wt_root / "wt-05", target_is_directory=True)
    assert producer.publish_active_project(rt, allow_incremental=False) == 10

    realpath_calls.clear()
    for _ in range(3):
        rt.invalidate_targets([retarget_file], fallback_cwd=str(single_alias))
    assert len(realpath_calls) == 1
    assert rt.take_changed_projects(resolver) == {"demo"}
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True) == 10
    assert calls["classified"] == ["wt-05"]
    assert rt.last_publish_was_incremental("demo") is True
    rt.shutdown()


def test_sweep_liveness_scope_shares_bare_orphan_and_bridge_scans_across_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import locks, reclaim, worktrees_incremental_liveness as liveness

    state_dir = tmp_path / "session-state"
    state_dir.mkdir()
    bridge_dir = state_dir / "sess-bridge"
    bridge_dir.mkdir()
    (bridge_dir / "bridge.lock").write_text(
        json.dumps({"pid": 42424, "worktree_id": "wt-a"}), encoding="utf-8",
    )

    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)
    monkeypatch.setattr(locks, "lock_is_live", lambda data: bool(data and data.get("pid") == 42424))

    bare_calls = 0

    def counting_bare_orphans() -> list[dict[str, str]]:
        nonlocal bare_calls
        bare_calls += 1
        return [{"worktree_id": "wt-b", "session_id": "sess-orphan"}]

    monkeypatch.setattr(reclaim, "find_bare_orphans", counting_bare_orphans)

    orig_scandir = os.scandir
    scandir_calls = 0

    def counting_scandir(path: Any = ".") -> Any:
        nonlocal scandir_calls
        if os.path.normpath(str(path)) == os.path.normpath(str(state_dir)):
            scandir_calls += 1
        return orig_scandir(path)

    monkeypatch.setattr(os, "scandir", counting_scandir)

    with liveness.sweep_liveness_scope():
        b1, s1 = liveness.collect_bare_orphan_observations()
        b2, s2 = liveness.collect_bare_orphan_observations()
        w1, l1, m1, d1 = liveness.collect_bridge_live_observations()
        w2, l2, m2, d2 = liveness.collect_bridge_live_observations()
        # Mutating returned copies must not corrupt the sweep cache.
        b1.add("mutated")
        w1.add("mutated")

    assert bare_calls == 1
    assert scandir_calls == 1
    assert b2 == {"wt-b"} and s2 == {"wt-b": frozenset({"sess-orphan"})}
    assert s1 == s2
    assert w2 == {"wt-a"} and "wt-a" in l2 and m1 == m2 and d1 == d2 == frozenset({"sess-bridge"})
    assert l1 == l2

    # Outside the scope, calls observe fresh again.
    liveness.collect_bare_orphan_observations()
    liveness.collect_bridge_live_observations()
    assert bare_calls == 2
    assert scandir_calls == 2


def test_display_scope_reuses_checkout_stamp_and_skips_absent_ref_dirs(
    tmp_path: Path,
) -> None:
    import subprocess
    from agent_worktrees import display_observation_memo as dom, git_classification_memo as gcm

    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    (repo / "a.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=repo, check=True, capture_output=True)
    wt = tmp_path / "wt-1"
    subprocess.run(
        ["git", "worktree", "add", "-b", "worktree/wt-1", str(wt), "main"],
        cwd=repo, check=True, capture_output=True,
    )

    packed_reads = dom._PackedReads()
    try:
        c_stamp = dom._classify_stamp(wt, False, "origin/main", packed_reads, branch="worktree/wt-1")
        assert c_stamp is not None
        s_cached = dom._snapshot_stamp(wt, packed_reads)
        s_direct = dom._snapshot_stamp(wt, None)
        assert s_cached == s_direct
        # Absent loose-ref directories (e.g. refs/tags/worktree) are tracked with ancestor identity.
        tags_wt_key = os.path.normcase(os.path.normpath(repo / ".git" / "refs" / "tags" / "worktree"))
        assert tags_wt_key in packed_reads._absent_dirs
        git_dir, common = gcm._git_dirs(wt)  # type: ignore[misc]
        packed = packed_reads.shared(common)[0]  # type: ignore[index]
        assert packed_reads.resolve_ref("worktree/wt-1", git_dir, common, packed) == gcm._resolve(
            "worktree/wt-1", git_dir, common, packed,
        )
        # Creating a conflicting tag in the SAME scope must invalidate the negative entry
        # and report ambiguity identically to git_classification_memo._resolve().
        head_oid = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wt, text=True).strip()
        tag_ref = repo / ".git" / "refs" / "tags" / "worktree" / "wt-1"
        tag_ref.parent.mkdir(parents=True, exist_ok=True)
        tag_ref.write_text(head_oid + "\n", encoding="utf-8")
        assert packed_reads.resolve_ref("worktree/wt-1", git_dir, common, packed) is None
        assert gcm._resolve("worktree/wt-1", git_dir, common, packed) is None
    finally:
        packed_reads.close()
    assert not packed_reads._absent_dirs


def test_snapshot_detects_index_and_head_change_after_classification_hit_in_same_scope(
    tmp_path: Path,
) -> None:
    import subprocess
    from agent_worktrees import display_observation_memo as dom

    dom.clear()
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    (repo / "a.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=repo, check=True, capture_output=True)
    wt = tmp_path / "wt-fin"
    subprocess.run(
        ["git", "worktree", "add", "-b", "worktree/wt-fin", str(wt), "main"],
        cwd=repo, check=True, capture_output=True,
    )

    tiers = {"wt-fin": dom.DORMANT}
    snap_calls = 0

    def compute_snapshot(_path: str) -> dict[str, str]:
        nonlocal snap_calls
        snap_calls += 1
        return {"call": str(snap_calls)}

    # Prime both classify and snapshot memos in scope 1.
    with dom.display_scope(tiers):
        dom.classifier("wt-fin", fetch=False)(
            str(wt), "worktree/wt-fin", fetch=False, remote="origin",
            default_branch="main", active_paths=set(),
        )
        assert dom.snapshot(str(wt), "wt-fin", compute_snapshot) == {"call": "1"}

    # In scope 2: classification hits memo, then index changes before snapshot lookup ->
    # snapshot MUST recompute instead of reusing a stale checkout stamp from classify.
    with dom.display_scope(tiers):
        dom.classifier("wt-fin", fetch=False)(
            str(wt), "worktree/wt-fin", fetch=False, remote="origin",
            default_branch="main", active_paths=set(),
        )
        (wt / "staged.txt").write_text("dirty\n", encoding="utf-8")
        subprocess.run(["git", "add", "staged.txt"], cwd=wt, check=True, capture_output=True)
        assert dom.snapshot(str(wt), "wt-fin", compute_snapshot) == {"call": "2"}
    dom.clear()


def test_sweep_liveness_scope_resolves_neutral_cwd_bare_orphan_per_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import reclaim, reclaim_binding, worktrees_incremental_liveness as liveness

    proj_a_dir = tmp_path / "projects" / "proj-a" / "worktrees"
    proj_b_dir = tmp_path / "projects" / "proj-b" / "worktrees"
    proj_a_dir.mkdir(parents=True)
    proj_b_dir.mkdir(parents=True)
    wt_root = tmp_path / "checkouts"
    neutral_cwd = tmp_path / "neutral-home"
    neutral_cwd.mkdir()

    sid = "11111111-1111-1111-1111-111111111111"
    _make_record(wt_root, proj_a_dir, "wt-a", project="proj-a")
    _make_record(
        wt_root, proj_b_dir, "wt-b", project="proj-b",
        sessions_list=[tracking.SessionEntry(session_id=sid, started_at="2026-12-10T00:00:00+00:00")],
    )

    state_dir = tmp_path / "session-state"
    sdir = state_dir / sid
    sdir.mkdir(parents=True)
    (sdir / "inuse.77777.lock").write_text("", encoding="utf-8")

    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: tmp_path / "projects" / (name or cfg.active_project() or "proj-a") / "worktrees")
    monkeypatch.setattr(
        reclaim, "build_process_table",
        lambda: {77777: {"pid": 77777, "ppid": 1, "name": "copilot", "cmdline": "copilot", "cwd": str(neutral_cwd)}},
    )
    monkeypatch.setattr(reclaim, "descendants_of", lambda pid, table: set())

    def stub_resolve(*, session_ids: Any = None, table: Any = None, **kw: Any) -> list[dict[str, Any]]:
        assert session_ids is not None and sid in set(session_ids)
        _cwd_entries, session_map = reclaim_binding._build_record_lookup()
        return [{
            "session_id": sid, "pid": 77777, "homing": "bare",
            "worktree_id": session_map.get(sid), "cwd": str(neutral_cwd),
        }]

    monkeypatch.setattr(reclaim_binding, "resolve_bound_copilots", stub_resolve)
    monkeypatch.setattr(reclaim, "resolve_bound_copilots", stub_resolve)

    orig_scandir = os.scandir
    state_scandirs = 0

    def counting_scandir(path: Any = ".") -> Any:
        nonlocal state_scandirs
        if os.path.normpath(str(path)) == os.path.normpath(str(state_dir)):
            state_scandirs += 1
        return orig_scandir(path)

    monkeypatch.setattr(os, "scandir", counting_scandir)

    with liveness.sweep_liveness_scope():
        with cfg.project_scope("proj-a"):
            wts_a, sids_a = liveness.collect_bare_orphan_observations()
        with cfg.project_scope("proj-b"):
            wts_b, sids_b = liveness.collect_bare_orphan_observations()

    assert state_scandirs == 1
    assert wts_a == set() and sids_a == {}
    assert wts_b == {"wt-b"} and sids_b == {"wt-b": frozenset({sid})}


def test_sweep_liveness_scan_failure_recovers_on_later_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import reclaim, reclaim_binding, worktrees_incremental_liveness as liveness

    proj_a_dir = tmp_path / "projects" / "proj-a" / "worktrees"
    proj_b_dir = tmp_path / "projects" / "proj-b" / "worktrees"
    proj_a_dir.mkdir(parents=True)
    proj_b_dir.mkdir(parents=True)
    wt_root = tmp_path / "checkouts"
    neutral_cwd = tmp_path / "neutral-home"
    neutral_cwd.mkdir()

    sid = "22222222-2222-2222-2222-222222222222"
    _make_record(wt_root, proj_a_dir, "wt-a", project="proj-a")
    _make_record(
        wt_root, proj_b_dir, "wt-b", project="proj-b",
        sessions_list=[tracking.SessionEntry(session_id=sid, started_at="2026-12-10T00:00:00+00:00")],
    )

    state_dir = tmp_path / "session-state"
    sdir = state_dir / sid
    sdir.mkdir(parents=True)
    (sdir / "inuse.77778.lock").write_text("", encoding="utf-8")

    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)
    monkeypatch.setattr(
        cfg, "tracking_dir",
        lambda name=None: tmp_path / "projects" / (name or cfg.active_project() or "proj-a") / "worktrees",
    )
    monkeypatch.setattr(
        reclaim, "build_process_table",
        lambda: {77778: {"pid": 77778, "ppid": 1, "name": "copilot", "cmdline": "copilot", "cwd": str(neutral_cwd)}},
    )
    monkeypatch.setattr(reclaim, "descendants_of", lambda pid, table: set())

    # First lock scan fails transiently on sdir (returns [], False); second succeeds.
    orig_checked = reclaim._lock_pids_checked
    attempts = 0

    def flaky_checked(entry: Path) -> tuple[list[int], bool]:
        nonlocal attempts
        if entry == sdir:
            attempts += 1
            if attempts == 1:
                return [], False
        return orig_checked(entry)

    monkeypatch.setattr(reclaim, "_lock_pids_checked", flaky_checked)

    def stub_resolve(*, session_ids: Any = None, table: Any = None, **kw: Any) -> list[dict[str, Any]]:
        if session_ids is None:
            return []
        assert sid in set(session_ids)
        _cwd_entries, session_map = reclaim_binding._build_record_lookup()
        return [{
            "session_id": sid, "pid": 77778, "homing": "bare",
            "worktree_id": session_map.get(sid), "cwd": str(neutral_cwd),
        }]

    monkeypatch.setattr(reclaim_binding, "resolve_bound_copilots", stub_resolve)
    monkeypatch.setattr(reclaim, "resolve_bound_copilots", stub_resolve)

    with liveness.sweep_liveness_scope():
        with cfg.project_scope("proj-a"):
            wts_a, _ = liveness.collect_bare_orphan_observations()
        with cfg.project_scope("proj-b"):
            wts_b, sids_b = liveness.collect_bare_orphan_observations()

    assert attempts >= 2
    assert wts_a == set()
    assert wts_b == {"wt-b"} and sids_b == {"wt-b": frozenset({sid})}


def test_sweep_liveness_falls_back_on_observation_unavailable_from_stale_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import push_timeout, reclaim, reclaim_binding, worktrees_incremental_liveness as liveness

    state_dir = tmp_path / "session-state"
    sid_bad = "33333333-3333-3333-3333-333333333333"
    bad_dir = state_dir / sid_bad
    bad_dir.mkdir(parents=True)
    (bad_dir / "inuse.99999.lock").write_text("", encoding="utf-8")

    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)
    monkeypatch.setattr(reclaim, "build_process_table", lambda: {88888: {"pid": 88888, "ppid": 1}})
    monkeypatch.setattr(reclaim, "descendants_of", lambda pid, table: set())

    fallback_calls = 0

    def stub_resolve(*, session_ids: Any = None, table: Any = None, **kw: Any) -> list[dict[str, Any]]:
        nonlocal fallback_calls
        if session_ids is not None:
            raise push_timeout.ObservationUnavailable("stale unobservable lock owner")
        fallback_calls += 1
        return [{
            "session_id": "44444444-4444-4444-4444-444444444444",
            "pid": 88888, "homing": "bare", "worktree_id": "wt-live", "cwd": "/tmp",
        }]

    monkeypatch.setattr(reclaim_binding, "resolve_bound_copilots", stub_resolve)
    monkeypatch.setattr(reclaim, "resolve_bound_copilots", stub_resolve)

    with liveness.sweep_liveness_scope():
        with cfg.project_scope("proj-a"):
            wts, sids = liveness.collect_bare_orphan_observations()

    assert fallback_calls == 1
    assert wts == {"wt-live"}
    assert sids == {"wt-live": frozenset({"44444444-4444-4444-4444-444444444444"})}


def test_sweep_liveness_scope_shares_scandir_uses_bridge_cache_and_preloaded_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from agent_worktrees import (
        locks, process_table_cache, reclaim, session_dir_cache,
        worktrees_incremental_liveness as liveness,
    )

    session_dir_cache.clear()
    monkeypatch.setattr(process_table_cache, "cached", lambda fn: fn())
    state_dir = tmp_path / "session-state"
    empty_dir = state_dir / "55555555-5555-5555-5555-555555555555"
    empty_dir.mkdir(parents=True)
    old_ts = time.time() - 10
    os.utime(empty_dir, (old_ts, old_ts))

    live_sid = "66666666-6666-6666-6666-666666666666"
    live_dir = state_dir / live_sid
    live_dir.mkdir(parents=True)
    (live_dir / "inuse.77779.lock").write_text("", encoding="utf-8")

    proj_dir = tmp_path / "projects" / "proj-a" / "worktrees"
    proj_dir.mkdir(parents=True)
    wt_root = tmp_path / "checkouts"
    rec = _make_record(
        wt_root, proj_dir, "wt-preloaded", project="proj-a",
        sessions_list=[tracking.SessionEntry(session_id=live_sid, started_at="2026-12-10T00:00:00+00:00")],
    )

    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)
    monkeypatch.setattr(
        reclaim, "build_process_table",
        lambda: {77779: {"pid": 77779, "ppid": 1, "name": "copilot", "cmdline": "copilot", "cwd": str(tmp_path)}},
    )
    monkeypatch.setattr(reclaim, "descendants_of", lambda pid, table: set())
    monkeypatch.setattr(sessions, "_is_process_alive", lambda pid: pid == 77779)
    monkeypatch.setattr(sessions, "_is_copilot_process", lambda pid: pid == 77779)
    monkeypatch.setattr(locks, "process_start_time", lambda pid: "start-77779")
    monkeypatch.setattr(
        tracking, "list_records",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("should reuse preloaded records")),
    )

    orig_scandir = os.scandir
    state_scandirs = 0

    def counting_scandir(path: Any = ".") -> Any:
        nonlocal state_scandirs
        if os.path.normpath(str(path)) == os.path.normpath(str(state_dir)):
            state_scandirs += 1
        return orig_scandir(path)

    monkeypatch.setattr(os, "scandir", counting_scandir)

    with liveness.sweep_liveness_scope():
        with cfg.project_scope("proj-a"):
            bare_wts, _ = liveness.collect_bare_orphan_observations(records=[rec])
            bridge_wts, _, _, known = liveness.collect_bridge_live_observations()

    assert state_scandirs == 1
    assert bare_wts == {"wt-preloaded"}
    assert bridge_wts == set()
    assert known == {empty_dir.name, live_sid}
    assert os.path.normcase(str(empty_dir)) in session_dir_cache._empty_bridge_lock_dirs


def test_record_lookup_scope_reuses_seeded_records_and_respects_monkeypatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import controller_lineage

    controller = tracking.WorktreeRecord(
        worktree_id="parent",
        branch="worktree/parent",
        worktree_path=str(tmp_path / "parent"),
        repo="example",
        machine="host",
        platform="windows",
        started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
        sessions=[
            tracking.SessionEntry("first", "2026-01-01T00:00:00", state="handed-off", successor="second"),
            tracking.SessionEntry("second", "2026-01-02T00:00:00", predecessor="first"),
        ],
    )
    child = tracking.WorktreeRecord(
        worktree_id="child",
        branch="worktree/child",
        worktree_path=str(tmp_path / "child"),
        repo="example",
        machine="host",
        platform="windows",
        started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
        controllers=[
            tracking.ControllerRelation(
                kind="session",
                source="explicit",
                relation_revision=1,
                created_at="2026-01-01T00:00:00",
                controller_ref="host/example/parent#first",
                controller_session_id="first",
            )
        ],
    )
    seeded = {("host", "example", "parent"): controller}
    load_calls = 0

    def forbidden_load(path: Path, *, copy_result: bool = True) -> tracking.WorktreeRecord:
        nonlocal load_calls
        load_calls += 1
        raise AssertionError(f"unexpected load_record({path}, copy_result={copy_result})")

    monkeypatch.setattr(tracking, "load_record", forbidden_load)
    with controller_lineage.record_lookup_scope(seeded):
        findings = controller_lineage.controller_findings(child, local_machine="host")
    assert load_calls == 0
    assert findings[0]["status"] == "resolved"
    assert findings[0]["terminal_session_id"] == "second"

    # Explicit monkeypatch of _default_record_loader bypasses seeded scope.
    custom_calls: list[tuple[str, str]] = []

    def custom_loader(project: str, worktree_id: str) -> tracking.WorktreeRecord | None:
        custom_calls.append((project, worktree_id))
        return None

    monkeypatch.setattr(controller_lineage, "_default_record_loader", custom_loader)
    with controller_lineage.record_lookup_scope(seeded):
        findings2 = controller_lineage.controller_findings(child, local_machine="host")
    assert custom_calls == [("example", "parent")]
    assert findings2[0]["status"] == "missing-record"


def test_delayed_second_project_carries_sweep_mux_snapshot_age_into_collected_from(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from agent_remote_driver import mux_inventory
    from agent_worktrees import psmux_observation, worktrees_producer

    wt_root, track_dir, rt, _calls = _setup_project(tmp_path, monkeypatch)
    _make_record(wt_root, track_dir, "wt-1")
    now = [500.0]
    rt._now = lambda: now[0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path / "psmux"))
    monkeypatch.delenv("COPILOT_DRIVER_PSMUX_NAMESPACE", raising=False)

    seen_collected_from: list[float | None] = []
    orig_publish = rt.publish

    def spy_publish(*args: Any, **kwargs: Any) -> None:
        seen_collected_from.append(kwargs.get("collected_from"))
        orig_publish(*args, **kwargs)

    monkeypatch.setattr(rt, "publish", spy_publish)
    monkeypatch.setattr(
        mux_inventory, "observe_memberships",
        lambda **kw: {"wt-wt-1": ("wt-wt-1", 1, "$1:100")},
    )
    monkeypatch.setattr(
        sessions, "mux_status_for_display",
        lambda ids: psmux_observation.display_status(ids),
    )

    with psmux_observation.sweep_display_scope():
        assert psmux_observation.list_session_memberships_for_sweep() == {"wt-wt-1": (1, "$1:100")}
        # Delay 3.0s (e.g. earlier project work or lifecycle wait) before publishing this project.
        now[0] = 503.0
        worktrees_producer.publish_active_project(rt)

    assert len(seen_collected_from) == 1
    assert seen_collected_from[0] == pytest.approx(500.0)


def test_periodic_pane_args_sweeper_paces_and_sweeps_launch_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from agent_worktrees import sessions_pane_args

    clock = [100.0]
    sweeper = sessions_pane_args.PeriodicPaneArgsSweeper(interval=300.0, now=lambda: clock[0])
    calls: list[float] = []
    assert sweeper.maybe_sweep(lambda: calls.append(clock[0])) is True
    clock[0] = 250.0
    assert sweeper.maybe_sweep(lambda: calls.append(clock[0])) is False
    clock[0] = 400.0
    assert sweeper.maybe_sweep(lambda: calls.append(clock[0])) is True
    assert calls == [100.0, 400.0]

    # Verify optimized _launch_args_roots + _sweep_root expires old handoffs and skips fresh ones.
    install_dir = tmp_path / "install"
    (install_dir / "pane-args").mkdir(parents=True)
    monkeypatch.setattr(cfg, "install_dir", lambda: install_dir)
    tracking_root = tmp_path / "tracking"
    pane_dir = tracking_root / "launch-attempts" / ("a" * 32) / ("b" * 32 + ".shell") / "pane-args"
    pane_dir.mkdir(parents=True)
    old_file = pane_dir / "aw-pane-old.json"
    fresh_file = pane_dir / "aw-pane-fresh.json"
    old_file.write_text("{}", encoding="utf-8")
    fresh_file.write_text("{}", encoding="utf-8")
    old_ts = time.time() - sessions_pane_args.PANE_ARGS_MAX_AGE - 60
    os.utime(old_file, (old_ts, old_ts))

    sessions_pane_args.sweep_mux_pane_args([tracking_root])
    assert not old_file.exists()
    assert fresh_file.exists()


def test_git_dirs_cache_reuses_settled_worktree_and_invalidates_on_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from agent_worktrees import git_classification_memo as gcm

    gcm.clear()
    wt = tmp_path / "wt"
    wt.mkdir()
    git_dir_a = tmp_path / "gitdir-a"
    git_dir_b = tmp_path / "gitdir-b"
    common_a = tmp_path / "common-a"
    for d in (git_dir_a, git_dir_b, common_a):
        d.mkdir()
    dot_git = wt / ".git"
    dot_git.write_text(f"gitdir: {git_dir_a}\n", encoding="utf-8")
    commondir = git_dir_a / "commondir"
    commondir.write_text(f"{common_a}\n", encoding="utf-8")
    old_ts = time.time() - 10
    os.utime(dot_git, (old_ts, old_ts))
    os.utime(commondir, (old_ts, old_ts))

    assert gcm._git_dirs(wt) == (git_dir_a, common_a)
    read_calls = 0
    orig_read_text = Path.read_text

    def counting_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal read_calls
        if self in (dot_git, commondir):
            read_calls += 1
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)
    assert gcm._git_dirs(wt) == (git_dir_a, common_a)
    assert read_calls == 0

    # Rewriting .git invalidates immediately.
    dot_git.write_text(f"gitdir: {git_dir_b}\n", encoding="utf-8")
    assert gcm._git_dirs(wt) == (git_dir_b, git_dir_b)
    assert read_calls >= 1
    gcm.clear()


def test_claim_display_scope_resolves_once_per_batch_and_honors_monkeypatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import claim_kinds_registry, worktrees_current_rows

    rec1 = _make_record(tmp_path, tmp_path, "wt-c1")
    rec2 = _make_record(tmp_path, tmp_path, "wt-c2")
    discover_calls = 0
    orig_discover = claim_kinds_registry.discover_claim_kind_contributions

    def counting_discover(*args: Any, **kwargs: Any) -> Any:
        nonlocal discover_calls
        discover_calls += 1
        return orig_discover(*args, **kwargs)

    monkeypatch.setattr(claim_kinds_registry, "discover_claim_kind_contributions", counting_discover)
    with worktrees_current_rows._claim_display_scope():
        worktrees_current_rows.populate_claims({}, rec1, None, current_only=True)
        worktrees_current_rows.populate_claims({}, rec2, None, current_only=True)
    # One pair of effective_* lookups at scope entry, zero per-record calls inside the loop.
    assert discover_calls == 2

    # Monkeypatching effective_pecking_order bypasses the cached scope.
    custom_calls = 0

    def custom_order() -> dict[str, int]:
        nonlocal custom_calls
        custom_calls += 1
        return {"pr": 0}

    monkeypatch.setattr(claim_kinds_registry, "effective_pecking_order", custom_order)
    with worktrees_current_rows._claim_display_scope():
        worktrees_current_rows.populate_claims({}, rec1, None, current_only=True)
    assert custom_calls == 1


def test_controller_record_lookup_scope_caches_session_targets_and_honors_monkeypatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from agent_worktrees import controller_lineage, session_projection

    state_dir = tmp_path / "session-state"
    sid = "77777777-7777-7777-7777-777777777777"
    sdir = state_dir / sid
    sdir.mkdir(parents=True)
    (sdir / session_projection.SIDECAR_NAME).write_text(
        json.dumps({
            "version": 1,
            "session_id": sid,
            "relations": [{"project": "example", "worktree_id": "parent", "role": "bound", "relation_revision": 1}],
            "overflow": False,
            "omitted_relations": 0,
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)

    parent = _make_record(tmp_path, tmp_path, "parent", project="example", sessions_list=[
        tracking.SessionEntry(sid, "2026-01-01T00:00:00"),
    ])
    rel = tracking.ControllerRelation(
        kind="session", source="explicit", relation_revision=1,
        created_at="2026-01-01T00:00:00", controller_session_id=sid,
    )
    child1 = _make_record(tmp_path, tmp_path, "child-1", project="example")
    child2 = _make_record(tmp_path, tmp_path, "child-2", project="example")
    child1.controllers = [rel]
    child2.controllers = [rel]
    seeded = {(parent.execution_machine, "example", "parent"): parent}

    is_restored_calls = 0
    orig_is_restored = session_projection.is_restored

    def counting_is_restored(session_id: str) -> bool:
        nonlocal is_restored_calls
        is_restored_calls += 1
        return orig_is_restored(session_id)

    monkeypatch.setattr(session_projection, "is_restored", counting_is_restored)
    with controller_lineage.record_lookup_scope(seeded):
        f1 = controller_lineage.controller_findings(child1, local_machine=parent.execution_machine)
        f2 = controller_lineage.controller_findings(child2, local_machine=parent.execution_machine)
    assert is_restored_calls == 1
    assert f1[0]["status"] == "resolved" and f2[0]["status"] == "resolved"

    # Monkeypatching session_projection.read bypasses the scoped target cache.
    custom_reads: list[str] = []

    def custom_read(session_id: str) -> dict[str, Any] | None:
        custom_reads.append(session_id)
        return None

    monkeypatch.setattr(session_projection, "read", custom_read)
    with controller_lineage.record_lookup_scope(seeded):
        f3 = controller_lineage.controller_findings(child1, local_machine=parent.execution_machine)
    assert custom_reads == [sid]
    assert f3[0]["status"] == "missing-projection"



