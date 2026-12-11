"""Tests for 3-tier active-worktree sweep cadence and claims-graph blast-radius scoping."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import (
    __main__ as core,
    config as cfg,
    git_ops,
    process_table_cache,
    reclaim,
    sessions,
    tracking,
    worktrees_producer as producer,
)
from agent_worktrees.status_monitor_roster_demand import RosterPublishCadence
from agent_worktrees.tracking_claims import ResourceClaim
from agent_worktrees.worktrees_runtime import WorktreesRuntime


def _make_record(
    wt_root: Path,
    track_dir: Path,
    wid: str,
    *,
    project: str = "demo",
    status: tracking.WorktreeStatus = "active",
    started_at: str = "2026-12-10T00:00:00+00:00",
    last_resumed_at: str = "",
    checkout: bool = True,
    resources: list[ResourceClaim] | None = None,
    sessions_list: list[tracking.SessionEntry] | None = None,
) -> tracking.WorktreeRecord:
    wt_path = wt_root / wid
    if checkout:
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
        started_at=started_at,
        last_resumed_at=last_resumed_at,
        resume_count=0,
        completed_at=None,
        title=f"Title {wid}",
        creation_nonce=f"nonce-{wid}",
        resources=list(resources or []),
        sessions=list(sessions_list or []),
    )
    yaml_path = track_dir / f"{wid}.yaml"
    tracking.save_record(rec, yaml_path)
    return tracking.load_record(yaml_path)


def _setup_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    projects: tuple[str, ...] = ("demo",),
    mux_live_ids: set[str] | None = None,
    proc_table: dict[int, dict[str, Any]] | None = None,
) -> tuple[dict[str, tuple[Path, Path]], WorktreesRuntime, dict[str, list[str]]]:
    session_dir = tmp_path / "session-state"
    session_dir.mkdir(parents=True, exist_ok=True)
    active_proj = [projects[0]]
    roots: dict[str, tuple[Path, Path]] = {}
    cfgs: dict[str, Any] = {}
    for proj in projects:
        track_dir = tmp_path / "projects" / proj / "worktrees"
        track_dir.mkdir(parents=True, exist_ok=True)
        wt_root = tmp_path / "checkouts" / proj
        wt_root.mkdir(parents=True, exist_ok=True)
        anchor = tmp_path / "anchors" / proj
        anchor.mkdir(parents=True, exist_ok=True)
        roots[proj] = (wt_root, track_dir)
        repo_cfg = SimpleNamespace(anchor=str(anchor), default_branch="main", remote="origin")
        cfgs[proj] = SimpleNamespace(
            default_repo=repo_cfg, repo_name=proj, machine="test-host", platform="linux",
        )

    live_mux = set(mux_live_ids or ())
    table_ref = [dict(proc_table or {})]

    monkeypatch.setattr(cfg, "project_name", lambda: active_proj[0])
    monkeypatch.setattr(cfg, "active_project", lambda: active_proj[0])
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_path / "projects" / (name or active_proj[0]))
    monkeypatch.setattr(
        cfg, "tracking_dir", lambda name=None: tmp_path / "projects" / (name or active_proj[0]) / "worktrees",
    )
    monkeypatch.setattr(cfg, "load_config", lambda _p=None, project=None, **_k: cfgs[project or active_proj[0]])
    monkeypatch.setattr(cfg, "detect_platform", lambda: "linux")
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: session_dir)
    monkeypatch.setattr(
        sessions,
        "mux_status_for_display",
        lambda ids: {
            wid: sessions.MuxInfo(exists=wid in live_mux, clients=1 if wid in live_mux else 0)
            for wid in ids
        },
    )
    monkeypatch.setattr(process_table_cache, "cached", lambda _fn: table_ref[0])
    monkeypatch.setattr(reclaim, "build_process_table", lambda: table_ref[0])
    monkeypatch.setattr(reclaim, "bare_orphan_worktree_ids", lambda: set())
    monkeypatch.setattr(reclaim, "live_bridge_worktrees", lambda: set())

    calls: dict[str, list[str]] = {"classified": [], "scanned": [], "scandir_session_state": []}
    orig_scan = sessions.scan_sessions_fast
    orig_scandir = os.scandir

    def spy_classify(recs: list[tracking.WorktreeRecord], *a: Any, **kw: Any) -> dict[str, git_ops.WorktreeStateInfo]:
        calls["classified"].extend(r.worktree_id for r in recs)
        return {
            r.worktree_id: git_ops.WorktreeStateInfo(
                state=git_ops.WorktreeState.ACTIVE if r.worktree_id in live_mux else git_ops.WorktreeState.UNUSED,
            )
            for r in recs
        }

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

    rt = WorktreesRuntime(tmp_path / "projection.db")
    rt.activate()
    rt._test_active_proj = active_proj  # type: ignore[attr-defined]
    rt._test_proc_table = table_ref  # type: ignore[attr-defined]
    return roots, rt, calls


def test_tiered_cadence_separates_active_background_and_full_intervals() -> None:
    clock = [100.0]
    cadence = RosterPublishCadence(
        clock=lambda: clock[0],
        min_change_interval=5.0,
        background_interval=300.0,
        full_backstop_interval=1800.0,
    )

    # Startup at t=100 -> full baseline.
    assert cadence.select_projects({"alpha"}, set(), {}, interval=30.0) == {"alpha"}
    assert cadence.sweep_mode("alpha") == "full"
    assert cadence.incremental_allowed("alpha") is False
    cadence.record_published("alpha", full=True)
    assert cadence.wait_seconds({"alpha"}, interval=30.0) == pytest.approx(30.0)

    # Targeted event at t=106 -> targeted incremental; tight 30s active tick stays at t=130.
    clock[0] = 106.0
    assert cadence.select_projects({"alpha"}, {"alpha"}, {}, interval=30.0) == {"alpha"}
    assert cadence.sweep_mode("alpha") == "targeted"
    assert cadence.incremental_allowed("alpha") is True
    cadence.record_published("alpha", full=False, mode="targeted")
    assert cadence.wait_seconds({"alpha"}, interval=30.0) == pytest.approx(24.0)

    # Tight active tick at t=130 -> active incremental (NOT full!).
    clock[0] = 130.0
    assert cadence.select_projects({"alpha"}, set(), {}, interval=30.0) == {"alpha"}
    assert cadence.sweep_mode("alpha") == "active"
    assert cadence.incremental_allowed("alpha") is True
    cadence.record_published("alpha", full=False, mode="active")
    assert cadence.wait_seconds({"alpha"}, interval=30.0) == pytest.approx(30.0)

    # Background tick at t=400 (300s after startup) -> background incremental (NOT full!).
    clock[0] = 400.0
    assert cadence.select_projects({"alpha"}, set(), {}, interval=30.0) == {"alpha"}
    assert cadence.sweep_mode("alpha") == "background"
    assert cadence.incremental_allowed("alpha") is True
    cadence.record_published("alpha", full=False, mode="background")

    # Next tight tick at t=430 returns to active incremental.
    clock[0] = 430.0
    assert cadence.select_projects({"alpha"}, set(), {}, interval=30.0) == {"alpha"}
    assert cadence.sweep_mode("alpha") == "active"
    cadence.record_published("alpha", full=False, mode="active")

    # Full safety backstop at t=1900 (1800s after startup) -> full publication.
    clock[0] = 1900.0
    assert cadence.select_projects({"alpha"}, set(), {}, interval=30.0) == {"alpha"}
    assert cadence.sweep_mode("alpha") == "full"
    assert cadence.incremental_allowed("alpha") is False


def test_active_sweep_touches_only_live_worktrees_and_transitive_claims_blast_radius(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    roots, rt, calls = _setup_env(tmp_path, monkeypatch, mux_live_ids={"wt-live"})
    wt_root, track_dir = roots["demo"]

    # Transitive in-project claim chain: wt-live -> wt-child -> wt-grandchild.
    grandchild = _make_record(wt_root, track_dir, "wt-grandchild")
    exec_machine = grandchild.execution_machine
    _make_record(
        wt_root, track_dir, "wt-child",
        resources=[ResourceClaim(kind="worktree", ref=f"{exec_machine}/demo/wt-grandchild", state="active")],
    )
    _make_record(
        wt_root, track_dir, "wt-live",
        resources=[ResourceClaim(kind="worktree", ref=f"{exec_machine}/demo/wt-child", state="active")],
    )
    for i in range(10):
        _make_record(wt_root, track_dir, f"wt-final-{i:02d}", status="finalized")
    for i in range(15):
        _make_record(wt_root, track_dir, f"wt-arch-{i:02d}", status="archived", checkout=False)
    for i in range(6):
        _make_record(wt_root, track_dir, f"wt-dormant-{i:02d}", started_at="2026-10-01T00:00:00+00:00")

    total = 34
    assert producer.publish_active_project(rt, allow_incremental=False) == total
    assert len(calls["classified"]) == total

    calls["classified"].clear()
    calls["scanned"].clear()
    calls["scandir_session_state"].clear()

    # Tight Tier-1 active sweep touches ONLY the live worktree + its transitive claim chain.
    assert producer.publish_active_project(rt, allow_incremental=True, sweep_mode="active") == total
    assert rt.last_publish_was_incremental("demo") is True
    assert set(calls["classified"]) == {"wt-live", "wt-child", "wt-grandchild"}
    assert set(calls["scanned"]) == {"wt-live", "wt-child", "wt-grandchild"}
    assert calls["scandir_session_state"] == []
    rt.shutdown()


def test_background_sweep_includes_warm_unfinalized_and_skips_passive_tier3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    roots, rt, calls = _setup_env(tmp_path, monkeypatch, mux_live_ids={"wt-live"})
    wt_root, track_dir = roots["demo"]

    recent_iso = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    old_iso = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()

    _make_record(wt_root, track_dir, "wt-live", started_at=recent_iso)
    _make_record(wt_root, track_dir, "wt-warm-unbound", started_at=recent_iso)
    _make_record(wt_root, track_dir, "wt-dormant-unbound", started_at=old_iso)
    for i in range(8):
        _make_record(wt_root, track_dir, f"wt-final-{i:02d}", status="finalized", started_at=recent_iso)
    for i in range(10):
        _make_record(wt_root, track_dir, f"wt-arch-{i:02d}", status="archived", checkout=False, started_at=recent_iso)

    total = 21
    assert producer.publish_active_project(rt, allow_incremental=False) == total

    calls["classified"].clear()
    calls["scanned"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True, sweep_mode="background") == total
    assert rt.last_publish_was_incremental("demo") is True
    assert set(calls["classified"]) == {"wt-live", "wt-warm-unbound"}
    assert set(calls["scanned"]) == {"wt-live", "wt-warm-unbound"}
    rt.shutdown()


def test_live_process_discovery_promotes_newly_started_bare_copilot_into_active_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    roots, rt, calls = _setup_env(tmp_path, monkeypatch)
    wt_root, track_dir = roots["demo"]
    recs = [
        _make_record(wt_root, track_dir, f"wt-{i:02d}", started_at="2026-10-01T00:00:00+00:00")
        for i in range(12)
    ]
    assert producer.publish_active_project(rt, allow_incremental=False) == 12

    # A bare Copilot process starts inside wt-07 without a mux session or YAML update.
    rt._test_proc_table[0] = {  # type: ignore[attr-defined]
        99999: {
            "pid": 99999,
            "ppid": 1,
            "name": "copilot",
            "cmd": f"copilot -C {recs[7].worktree_path} --allow-all",
        },
    }
    calls["classified"].clear()
    calls["scandir_session_state"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True, sweep_mode="active") == 12
    assert rt.last_publish_was_incremental("demo") is True
    assert calls["classified"] == ["wt-07"]
    assert calls["scandir_session_state"] == []
    rt.shutdown()


def test_mid_sweep_shell_mutation_stays_incremental_and_targets_cross_project_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    roots, rt, calls = _setup_env(
        tmp_path, monkeypatch, projects=("parent", "child", "unrelated"), mux_live_ids={"p-00"},
    )
    p_root, p_track = roots["parent"]
    c_root, c_track = roots["child"]
    u_root, u_track = roots["unrelated"]

    c_recs = [_make_record(c_root, c_track, f"c-{i:02d}", project="child") for i in range(10)]
    exec_machine = c_recs[0].execution_machine
    p_recs = [
        _make_record(
            p_root, p_track, "p-00", project="parent",
            resources=[ResourceClaim(kind="worktree", ref=f"{exec_machine}/child/c-01", state="active")],
        ),
        *[_make_record(p_root, p_track, f"p-{i:02d}", project="parent") for i in range(1, 10)],
    ]
    _make_record(u_root, u_track, "u-00", project="unrelated")

    def resolver(path: str) -> str | None:
        s = str(path)
        for proj, (wr, td) in roots.items():
            if s.startswith(str(wr)) or s.startswith(str(td)):
                return proj
        return None

    rt.set_project_resolver(resolver)

    for proj, count in (("child", 10), ("parent", 10), ("unrelated", 1)):
        rt._test_active_proj[0] = proj  # type: ignore[attr-defined]
        assert producer.publish_active_project(rt, allow_incremental=False) == count

    # Inject a shell mutation (targets=None) AND a scratch-path write (/tmp/...) MID-SWEEP.
    rt._test_active_proj[0] = "parent"  # type: ignore[attr-defined]
    unrelated_epoch_before = rt.publication_epoch("unrelated")
    injected = False

    def inject_mid_sweep(_project: str, _records: list[tracking.WorktreeRecord]) -> None:
        nonlocal injected
        if not injected:
            injected = True
            rt.invalidate_targets(None, fallback_cwd=p_recs[0].worktree_path)
            rt.invalidate_targets(["/tmp/outside-scratch-file.json"], fallback_cwd=p_recs[0].worktree_path)

    rt.note_changed(p_recs[2].worktree_path)
    assert rt.take_changed_projects(resolver) == {"parent"}
    calls["classified"].clear()
    assert producer.publish_active_project(
        rt, allow_incremental=True, observe_records=inject_mid_sweep,
    ) == 10
    assert calls["classified"] == ["p-02"]
    assert rt.publication_epoch("unrelated") == unrelated_epoch_before

    # Follow-up must be 1-of-N incremental for p-00 (parent) AND c-01 (child), never full!
    changed = rt.take_changed_projects(resolver)
    assert changed == {"parent", "child"}

    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True) == 10
    assert calls["classified"] == ["p-00"]
    assert rt.last_publish_was_incremental("parent") is True

    rt._test_active_proj[0] = "child"  # type: ignore[attr-defined]
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True) == 10
    assert calls["classified"] == ["c-01"]
    assert rt.last_publish_was_incremental("child") is True

    # Editing an UNCLAIMED child worktree does not drag parent into a full resweep.
    rt.note_changed(c_recs[5].worktree_path)
    assert rt.take_changed_projects(resolver) == {"child"}

    # Editing the CLAIMED child worktree targets ONLY p-00 in parent (1-of-10 incremental).
    rt.note_changed(c_recs[1].worktree_path)
    assert rt.take_changed_projects(resolver) == {"child", "parent"}
    rt._test_active_proj[0] = "parent"  # type: ignore[attr-defined]
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True) == 10
    assert calls["classified"] == ["p-00"]
    assert rt.last_publish_was_incremental("parent") is True
    rt.shutdown()
