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
    import platform as platform_mod
    from agent_worktrees import procs, windows_process_census, worktrees_sweep_tiers

    roots, rt, calls = _setup_env(tmp_path, monkeypatch)
    wt_root, track_dir = roots["demo"]
    recs = [
        _make_record(
            wt_root, track_dir, f"wt-{i:02d}",
            started_at="2026-10-01T00:00:00+00:00",
            sessions_list=[tracking.SessionEntry(session_id=f"sess-{i:02d}", started_at="2026-10-01T00:00:00+00:00")],
        )
        for i in range(12)
    ]
    assert producer.publish_active_project(rt, allow_incremental=False) == 12

    # 1. Real reclaim.build_process_table() schema ({ppid, name, start_time}) on Linux:
    #    session-host wrapper detected via /proc/<pid>/cmdline + /proc/<pid>/cwd.
    rt._test_proc_table[0] = {  # type: ignore[attr-defined]
        99991: {"ppid": 1, "name": "python3.12", "start_time": "100"},
    }
    monkeypatch.setattr(platform_mod, "system", lambda: "Linux")
    monkeypatch.setattr(
        worktrees_sweep_tiers, "_inspect_linux_proc",
        lambda pid, _name: (True, [recs[7].worktree_path], []) if pid == 99991 else (False, [], []),
    )
    calls["classified"].clear()
    calls["scandir_session_state"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True, sweep_mode="active") == 12
    assert rt.last_publish_was_incremental("demo") is True
    assert calls["classified"] == ["wt-07"]
    assert calls["scandir_session_state"] == []

    # 2. Windows real process-table schema via native PEB command_line + _win_read_cwd.
    rt._test_proc_table[0] = {  # type: ignore[attr-defined]
        99992: {"ppid": 1, "name": "copilot.exe", "start_time": "200"},
    }
    monkeypatch.setattr(platform_mod, "system", lambda: "Windows")
    monkeypatch.setattr(procs, "_win_kernel32", lambda: object())
    monkeypatch.setattr(windows_process_census, "command_line", lambda pid: "copilot.exe --resume=sess-03" if pid == 99992 else None)
    monkeypatch.setattr(procs, "_win_read_cwd", lambda _k32, pid: (recs[3].worktree_path, "copilot.exe") if pid == 99992 else (None, None))
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True, sweep_mode="active") == 12
    assert rt.last_publish_was_incremental("demo") is True
    assert set(calls["classified"]) == {"wt-03"}

    # 3. macOS / fallback with EMPTY build_process_table() (no /proc on Darwin):
    #    table-free lock-PID liveness check on registered session still promotes wt-05.
    state_dir = sessions._session_state_dir()
    (state_dir / "sess-05").mkdir(parents=True, exist_ok=True)
    (state_dir / "sess-05" / "inuse.99993.lock").write_text("", encoding="utf-8")
    rt._test_proc_table[0] = {}  # type: ignore[attr-defined]
    monkeypatch.setattr(platform_mod, "system", lambda: "Darwin")
    monkeypatch.setattr(sessions, "_is_process_alive", lambda pid: pid == 99993)
    monkeypatch.setattr(sessions, "_is_copilot_process", lambda pid: pid == 99993)
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True, sweep_mode="active") == 12
    assert rt.last_publish_was_incremental("demo") is True
    assert set(calls["classified"]) == {"wt-05"}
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
    rt._test_active_proj[0] = "child"  # type: ignore[attr-defined]
    assert producer.publish_active_project(rt, allow_incremental=True) == 10
    rt._test_active_proj[0] = "parent"  # type: ignore[attr-defined]
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True) == 10
    assert calls["classified"] == ["p-00"]
    assert rt.last_publish_was_incremental("parent") is True

    # Mixed hook batch (known worktree file + /tmp scratch file) must NOT escalate to untargeted full resweep.
    rt._test_active_proj[0] = "parent"  # type: ignore[attr-defined]
    rt.invalidate_targets(
        [str(Path(p_recs[3].worktree_path) / "src.py"), "/tmp/mixed-batch-output.json"],
        fallback_cwd=p_recs[3].worktree_path,
    )
    assert rt.take_changed_projects(resolver) == {"parent"}
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True) == 10
    assert calls["classified"] == ["p-03"]
    assert rt.last_publish_was_incremental("parent") is True
    rt.shutdown()


def test_three_project_transitive_claim_chain_schedules_and_notifies_all_hops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A/a1 (live) -> B/b1 (inactive) -> C/c1 (inactive): forward scheduling & reverse invalidation."""
    roots, rt, calls = _setup_env(
        tmp_path, monkeypatch, projects=("proj-a", "proj-b", "proj-c"), mux_live_ids={"a1"},
    )
    a_root, a_track = roots["proj-a"]
    b_root, b_track = roots["proj-b"]
    c_root, c_track = roots["proj-c"]

    c_recs = [_make_record(c_root, c_track, f"c{i}", project="proj-c") for i in range(1, 7)]
    em = c_recs[0].execution_machine
    b_recs = [
        _make_record(
            b_root, b_track, "b1", project="proj-b",
            resources=[ResourceClaim(kind="worktree", ref=f"{em}/proj-c/c1", state="active")],
        ),
        *[_make_record(b_root, b_track, f"b{i}", project="proj-b") for i in range(2, 7)],
    ]
    a_recs = [
        _make_record(
            a_root, a_track, "a1", project="proj-a",
            resources=[ResourceClaim(kind="worktree", ref=f"{em}/proj-b/b1", state="active")],
        ),
        *[_make_record(a_root, a_track, f"a{i}", project="proj-a") for i in range(2, 7)],
    ]

    def resolver(path: str) -> str | None:
        s = str(path)
        for proj, (wr, td) in roots.items():
            if s.startswith(str(wr)) or s.startswith(str(td)):
                return proj
        return None

    rt.set_project_resolver(resolver)
    for proj in ("proj-c", "proj-b", "proj-a"):
        rt._test_active_proj[0] = proj  # type: ignore[attr-defined]
        assert producer.publish_active_project(rt, allow_incremental=False) == 6

    # 1. Forward transitive scheduling: proj-c/c1 is claimed even though proj-b/b1 is inactive.
    assert rt.active_claimed_projects() == {"proj-a", "proj-b", "proj-c"}
    assert rt.active_claimed_worktrees("proj-c") == {"c1"}
    rt._test_active_proj[0] = "proj-c"  # type: ignore[attr-defined]
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True, sweep_mode="active") == 6
    assert rt.last_publish_was_incremental("proj-c") is True
    assert calls["classified"] == ["c1"]

    # 2. Reverse transitive invalidation: editing C/c1 targets B/b1 AND A/a1 incrementally.
    a_epoch_before = rt.publication_epoch("proj-a")
    rt.note_changed(c_recs[0].worktree_path)
    assert rt.publication_epoch("proj-a") != a_epoch_before
    assert rt.take_changed_projects(resolver) == {"proj-a", "proj-b", "proj-c"}

    for proj, expected in (("proj-b", ["b1"]), ("proj-a", ["a1"])):
        rt._test_active_proj[0] = proj  # type: ignore[attr-defined]
        calls["classified"].clear()
        assert producer.publish_active_project(rt, allow_incremental=True) == 6
        assert rt.last_publish_was_incremental(proj) is True
        assert calls["classified"] == expected

    # 3. Unpublished intermediate (discard proj-b snapshot) falls back safely to untargeted proj-a.
    rt.incremental.discard("proj-b")
    rt.note_changed(c_recs[0].worktree_path)
    assert {"proj-a", "proj-c"} <= rt.take_changed_projects(resolver)
    rt._test_active_proj[0] = "proj-a"  # type: ignore[attr-defined]
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True) == 6
    assert len(calls["classified"]) == 6
    assert rt.last_publish_was_incremental("proj-a") is False
    _ = (a_recs, b_recs)
    rt.shutdown()


def test_large_active_roster_above_half_threshold_still_skips_passive_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """40 live + 30 archived rows (> max(32, 70//2)) must stay incremental on active ticks."""
    live_ids = {f"wt-live-{i:02d}" for i in range(40)}
    roots, rt, calls = _setup_env(tmp_path, monkeypatch, mux_live_ids=live_ids)
    wt_root, track_dir = roots["demo"]
    for i in range(40):
        _make_record(wt_root, track_dir, f"wt-live-{i:02d}")
    for i in range(30):
        _make_record(wt_root, track_dir, f"wt-arch-{i:02d}", status="archived", checkout=False)

    assert producer.publish_active_project(rt, allow_incremental=False) == 70
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True, sweep_mode="active") == 70
    assert rt.last_publish_was_incremental("demo") is True
    assert set(calls["classified"]) == live_ids
    rt.shutdown()


def test_mid_sweep_unclaimed_child_edit_does_not_force_parent_resweep_and_new_claim_is_not_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    roots, rt, calls = _setup_env(
        tmp_path, monkeypatch, projects=("parent", "child"), mux_live_ids={"p1"},
    )
    p_root, p_track = roots["parent"]
    c_root, c_track = roots["child"]

    c_recs = [_make_record(c_root, c_track, f"c{i}", project="child") for i in range(1, 7)]
    em = c_recs[0].execution_machine
    p_recs = [
        _make_record(
            p_root, p_track, "p1", project="parent",
            resources=[ResourceClaim(kind="worktree", ref=f"{em}/child/c1", state="active")],
        ),
        *[_make_record(p_root, p_track, f"p{i}", project="parent") for i in range(2, 7)],
    ]

    def resolver(path: str) -> str | None:
        s = str(path)
        for proj, (wr, td) in roots.items():
            if s.startswith(str(wr)) or s.startswith(str(td)):
                return proj
        return None

    rt.set_project_resolver(resolver)
    for proj in ("child", "parent"):
        rt._test_active_proj[0] = proj  # type: ignore[attr-defined]
        assert producer.publish_active_project(rt, allow_incremental=False) == 6

    # 1. Editing UNCLAIMED child/c5 mid-sweep of parent must NOT queue parent for a full resweep.
    rt._test_active_proj[0] = "parent"  # type: ignore[attr-defined]
    fired = False

    def edit_unclaimed_child(_project: str, _records: list[tracking.WorktreeRecord]) -> None:
        nonlocal fired
        if not fired:
            fired = True
            rt.note_changed(c_recs[4].worktree_path)

    assert producer.publish_active_project(
        rt, allow_incremental=True, sweep_mode="active", observe_records=edit_unclaimed_child,
    ) == 6
    assert rt.take_changed_projects(resolver) == {"child"}

    # 2. Brand-new claim discovered mid-sweep (p2 -> new child2) while child2 & p3 change
    #    must queue a safe follow-up for parent instead of dropping p2.
    rt.incremental.discard("parent")
    rt._project_dependencies.pop("parent", None)
    rt._dependent_projects.pop("child", None)
    fired2 = False

    def edit_new_dep_and_other_parent(_project: str, _records: list[tracking.WorktreeRecord]) -> None:
        nonlocal fired2
        if not fired2:
            fired2 = True
            rt.note_changed(c_recs[0].worktree_path)
            rt.note_changed(p_recs[2].worktree_path)

    assert producer.publish_active_project(
        rt, allow_incremental=False, observe_records=edit_new_dep_and_other_parent,
    ) == 6
    assert "parent" in rt.take_changed_projects(resolver)
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True) == 6
    assert len(calls["classified"]) == 6

    # Clear pending child publish from subtest 2 before subtest 3.
    rt._test_active_proj[0] = "child"  # type: ignore[attr-defined]
    assert producer.publish_active_project(rt, allow_incremental=True) == 6
    rt._test_active_proj[0] = "parent"  # type: ignore[attr-defined]

    # 3. New worktree-level claim edge p2 -> child/c2 added while child is ALREADY
    #    a registered dependency of parent, with concurrent edit to c2 mid-sweep.
    p_recs[1].resources.append(ResourceClaim(kind="worktree", ref=f"{em}/child/c2", state="active"))
    tracking.save_record(p_recs[1], p_track / "p2.yaml")
    fired3 = False

    def edit_newly_claimed_child_c2(_project: str, _records: list[tracking.WorktreeRecord]) -> None:
        nonlocal fired3
        if not fired3:
            fired3 = True
            rt.note_changed(c_recs[1].worktree_path)

    rt.note_changed(p_recs[1].worktree_path)
    assert rt.take_changed_projects(resolver) == {"parent"}
    assert producer.publish_active_project(
        rt, allow_incremental=True, observe_records=edit_newly_claimed_child_c2,
    ) == 6
    # Concurrent edit to newly-claimed c2 must queue a follow-up on parent (never dropped).
    assert {"parent", "child"} <= rt.take_changed_projects(resolver)
    rt.shutdown()


def test_recently_resumed_worktree_stays_in_active_tier_for_60s_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    roots, rt, calls = _setup_env(tmp_path, monkeypatch)
    wt_root, track_dir = roots["demo"]
    just_now = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
    two_hours_ago = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    _make_record(wt_root, track_dir, "wt-recent", last_resumed_at=just_now, started_at=two_hours_ago)
    _make_record(wt_root, track_dir, "wt-warm", started_at=two_hours_ago)
    for i in range(6):
        _make_record(wt_root, track_dir, f"wt-arch-{i}", status="archived", checkout=False)

    assert producer.publish_active_project(rt, allow_incremental=False) == 8
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True, sweep_mode="active") == 8
    assert rt.last_publish_was_incremental("demo") is True
    assert calls["classified"] == ["wt-recent"]

    # Long-running session exits on an old checkout whose last_message_at is recent:
    # successive active ticks must keep observing it for the full RECENT_SECONDS window.
    old_iso = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    _make_record(wt_root, track_dir, "wt-old-session", started_at=old_iso)
    assert producer.publish_active_project(rt, allow_incremental=False) == 9
    snap = rt.incremental.get("demo")
    assert snap is not None
    snap.rows["wt-old-session"]["message_activity"] = {"version": 1, "last_message_at": just_now}
    for _ in range(2):
        calls["classified"].clear()
        assert producer.publish_active_project(rt, allow_incremental=True, sweep_mode="active") == 9
        assert rt.last_publish_was_incremental("demo") is True
        assert "wt-old-session" in calls["classified"]
        # Re-preserve recent message_activity in the updated snapshot row (mock scan_sessions has no events.jsonl).
        snap2 = rt.incremental.get("demo")
        assert snap2 is not None
        snap2.rows["wt-old-session"]["message_activity"] = {"version": 1, "last_message_at": just_now}
    rt.shutdown()


def test_incremental_publish_does_not_traverse_clean_records_for_claim_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import worktrees_sweep_tiers

    roots, rt, _calls = _setup_env(tmp_path, monkeypatch, projects=("parent", "child"))
    p_root, p_track = roots["parent"]
    c_root, c_track = roots["child"]
    c0 = _make_record(c_root, c_track, "c0", project="child")
    p_recs = [
        _make_record(
            p_root, p_track, f"p{i}", project="parent",
            resources=[ResourceClaim(kind="worktree", ref=f"{c0.execution_machine}/child/c0", state="active")] if i == 0 else [],
        )
        for i in range(10)
    ]
    resolver = lambda p: "parent" if str(p).startswith(str(p_root)) else ("child" if str(p).startswith(str(c_root)) else None)
    rt.set_project_resolver(resolver)
    rt._test_active_proj[0] = "child"  # type: ignore[attr-defined]
    assert producer.publish_active_project(rt, allow_incremental=False) == 1
    rt._test_active_proj[0] = "parent"  # type: ignore[attr-defined]
    assert producer.publish_active_project(rt, allow_incremental=False) == 10

    seen_edge_ids: list[str] = []
    orig_edges = worktrees_sweep_tiers.cross_project_claim_edges

    def spy_edges(project: str, recs: Any, **kw: Any) -> Any:
        rec_list = list(recs)
        seen_edge_ids.extend(r.worktree_id for r in rec_list)
        return orig_edges(project, rec_list, **kw)

    monkeypatch.setattr(worktrees_sweep_tiers, "cross_project_claim_edges", spy_edges)
    rt.note_changed(p_recs[5].worktree_path)
    assert rt.take_changed_projects(resolver) == {"parent"}
    assert producer.publish_active_project(rt, allow_incremental=True) == 10
    assert seen_edge_ids == ["p5"]
    assert ("p0", "child", "c0") in rt._project_claim_edges["parent"]
    rt.shutdown()


def test_return_to_project_cross_project_claim_chain_notifies_same_project_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A/parent -> B/middle -> A/child: editing A/child must also notify A/parent incrementally."""
    roots, rt, calls = _setup_env(tmp_path, monkeypatch, projects=("proj-a", "proj-b"))
    a_root, a_track = roots["proj-a"]
    b_root, b_track = roots["proj-b"]

    a_child = _make_record(a_root, a_track, "a-child", project="proj-a")
    em = a_child.execution_machine
    _make_record(
        b_root, b_track, "b-mid", project="proj-b",
        resources=[ResourceClaim(kind="worktree", ref=f"{em}/proj-a/a-child", state="active")],
    )
    _make_record(
        a_root, a_track, "a-parent", project="proj-a",
        resources=[ResourceClaim(kind="worktree", ref=f"{em}/proj-b/b-mid", state="active")],
    )
    for i in range(6):
        _make_record(a_root, a_track, f"a-other-{i}", project="proj-a")
        _make_record(b_root, b_track, f"b-other-{i}", project="proj-b")

    resolver = lambda p: "proj-a" if str(p).startswith(str(a_root)) else ("proj-b" if str(p).startswith(str(b_root)) else None)
    rt.set_project_resolver(resolver)
    for proj, cnt in (("proj-a", 8), ("proj-b", 7), ("proj-a", 8)):
        rt._test_active_proj[0] = proj  # type: ignore[attr-defined]
        assert producer.publish_active_project(rt, allow_incremental=False) == cnt

    rt.note_changed(a_child.worktree_path)
    assert rt.take_changed_projects(resolver) == {"proj-a", "proj-b"}
    rt._test_active_proj[0] = "proj-a"  # type: ignore[attr-defined]
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True) == 8
    assert rt.last_publish_was_incremental("proj-a") is True
    assert set(calls["classified"]) == {"a-child", "a-parent"}
    rt.shutdown()


def test_custom_worktree_root_and_snapshot_root_index_avoid_global_full_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom config.yaml worktree_root and SnapshotRootIndex fallback keep sweeps incremental."""
    from agent_worktrees import installer, repos, resident_push

    # 1. CachedProjectResolver reads custom repos.<name>.worktree_root from config.yaml.
    proj_dir = tmp_path / "projects" / "custom-proj"
    proj_dir.mkdir(parents=True)
    custom_wt_root = tmp_path / "src" / ".worktrees" / "custom-proj"
    custom_wt_root.mkdir(parents=True)
    (proj_dir / "config.yaml").write_text(
        f"repos:\n  custom-proj:\n    worktree_root: {custom_wt_root}\n",
        encoding="utf-8",
    )
    proj_yaml = tmp_path / "projects.yaml"
    proj_yaml.write_text("projects: {}\n", encoding="utf-8")
    repos_yaml = tmp_path / "repos.yaml"
    repos_yaml.write_text("repos: {}\n", encoding="utf-8")

    monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_path / "projects" / str(name or "custom-proj"))
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: tmp_path / "projects" / str(name or "custom-proj") / "worktrees")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "linux")
    monkeypatch.setattr(installer, "projects_yaml_path", lambda: proj_yaml)
    monkeypatch.setattr(repos, "_repos_yaml_path", lambda: repos_yaml)
    monkeypatch.setattr(
        installer, "read_projects_registry",
        lambda strict=False: {"projects": {"custom-proj": {"anchor": str(tmp_path / "src" / "custom-proj")}}},
    )
    monkeypatch.setattr(repos, "read_registry", lambda strict=False: SimpleNamespace(repos={}))

    resolver = resident_push.CachedProjectResolver({}, None)
    resolver.refresh()
    assert resolver(str(custom_wt_root / "wt-01")) == "custom-proj"

    # 2. Even when an external resolver returns None for a custom-path worktree,
    #    WorktreesRuntime falls back to SnapshotRootIndex.project_for() and stays 1-of-N incremental.
    roots, rt, calls = _setup_env(tmp_path / "rt", monkeypatch, projects=("alpha", "beta"))
    a_root, a_track = roots["alpha"]
    b_root, b_track = roots["beta"]
    a_recs = [_make_record(a_root, a_track, f"a-{i}", project="alpha") for i in range(6)]
    for i in range(6):
        _make_record(b_root, b_track, f"b-{i}", project="beta")
    for proj in ("alpha", "beta"):
        rt._test_active_proj[0] = proj  # type: ignore[attr-defined]
        assert producer.publish_active_project(rt, allow_incremental=False) == 6

    blind_resolver = lambda _p: None
    rt.set_project_resolver(blind_resolver)
    beta_ep_before = rt.publication_epoch("beta")
    rt.note_changed(a_recs[2].worktree_path)
    assert rt.publication_epoch("beta") == beta_ep_before
    assert rt.take_changed_projects(blind_resolver) == {"alpha"}
    rt._test_active_proj[0] = "alpha"  # type: ignore[attr-defined]
    calls["classified"].clear()
    assert producer.publish_active_project(rt, allow_incremental=True) == 6
    assert rt.last_publish_was_incremental("alpha") is True
    assert calls["classified"] == ["a-2"]

    # 3. Single-project claim/allocation tracking_write verbs scope to their project.
    for verb in ("claim_bind", "worktree_allocation", "resource_relationship"):
        beta_ep = rt.publication_epoch("beta")
        alpha_ep = rt.publication_epoch("alpha")
        monkeypatch.setattr(rt.native_observations, "compute", lambda *a: {"ok": True})
        rt.native_compute("tracking_write", {"verb": verb, "args": {"project": "alpha"}})
        assert rt.publication_epoch("alpha") != alpha_ep
        assert rt.publication_epoch("beta") == beta_ep
    rt.shutdown()


def test_config_worktree_roots_selects_only_effective_default_repo_and_snapshot_root_ambiguity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-repo config.yaml selects only effective repo; equivalent snapshot roots stay ambiguous."""
    from agent_worktrees import installer, repos, resident_push
    from agent_worktrees.worktrees_runtime_contract import SnapshotRootIndex

    # 1. Alpha's config.yaml lists BOTH alpha and beta repos; beta's root must NEVER map to alpha.
    alpha_wt = tmp_path / "wt-alpha"
    beta_wt = tmp_path / "wt-beta"
    alpha_wt.mkdir()
    beta_wt.mkdir()
    alpha_dir = tmp_path / "projects" / "alpha"
    beta_dir = tmp_path / "projects" / "beta"
    alpha_dir.mkdir(parents=True)
    beta_dir.mkdir(parents=True)
    (alpha_dir / "config.yaml").write_text(
        f"repo_name: beta\nrepos:\n  alpha:\n    worktree_root: {alpha_wt}\n  beta:\n    anchor: {tmp_path / 'src' / 'beta'}\n    worktree_root: {beta_wt}\n",
        encoding="utf-8",
    )
    (beta_dir / "config.yaml").write_text(
        f"repos:\n  beta:\n    worktree_root: {beta_wt}\n",
        encoding="utf-8",
    )
    alias_wt = tmp_path / "wt-actual"
    alias_wt.mkdir()
    alias_dir = tmp_path / "projects" / "alias"
    alias_dir.mkdir(parents=True)
    (alias_dir / "config.yaml").write_text(
        f"repos:\n  actual:\n    anchor: {tmp_path / 'src' / 'actual'}\n    worktree_root: {alias_wt}\n",
        encoding="utf-8",
    )
    proj_yaml = tmp_path / "projects.yaml"
    proj_yaml.write_text("projects: {}\n", encoding="utf-8")
    repos_yaml = tmp_path / "repos.yaml"
    repos_yaml.write_text("repos: {}\n", encoding="utf-8")

    monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_path / "projects" / str(name or "alpha"))
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: tmp_path / "projects" / str(name or "alpha") / "worktrees")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "linux")
    monkeypatch.setattr(installer, "projects_yaml_path", lambda: proj_yaml)
    monkeypatch.setattr(repos, "_repos_yaml_path", lambda: repos_yaml)
    monkeypatch.setattr(
        installer, "read_projects_registry",
        lambda strict=False: {
            "projects": {
                "alpha": {"anchor": str(tmp_path / "src" / "alpha")},
                "beta": {"anchor": str(tmp_path / "src" / "beta")},
                "alias": {"anchor": str(tmp_path / "src" / "alias")},
            }
        },
    )
    monkeypatch.setattr(repos, "read_registry", lambda strict=False: SimpleNamespace(repos={}))

    resolver = resident_push.CachedProjectResolver({}, None)
    resolver.refresh()
    assert resolver(str(alpha_wt / "a1")) == "alpha"
    assert resolver(str(beta_wt / "b1")) == "beta"
    assert resolver(str(alias_wt / "x1")) == "alias"

    # 2. Equivalent lexical (/shared/wt vs /shared/wt/.) and canonical symlink roots registered
    #    under two projects must resolve to None (ambiguous), never silently favoring one project.
    shared = tmp_path / "shared" / "wt"
    shared.mkdir(parents=True)

    idx = SnapshotRootIndex()
    idx.set_project("alpha", {"a1": {"workspace": str(shared)}})
    idx.set_project("beta", {"b1": {"workspace": f"{shared}/."}})
    assert idx.project_for(str(shared / "file.py")) is None
    assert idx.project_for(f"{shared}/./file.py") is None

    symlink_wt = tmp_path / "link-wt"
    try:
        symlink_wt.symlink_to(shared, target_is_directory=True)
    except (OSError, NotImplementedError):
        return

    idx2 = SnapshotRootIndex()
    idx2.set_project("alpha", {"a1": {"workspace": str(shared)}})
    idx2.set_project("beta", {"b1": {"workspace": str(symlink_wt)}})
    assert idx2.project_for(str(shared / "file.py")) is None
    assert idx2.project_for(str(symlink_wt / "file.py")) is None


def test_active_sweep_excludes_passive_pending_handoffs_and_passive_claimed_but_traverses_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Archived/finalized records stay passive in Tier-1 unless directly live, while active grandchildren still close."""
    roots, rt, calls = _setup_env(
        tmp_path, monkeypatch, projects=("parent", "child"), mux_live_ids={"p-live", "p-final-mux"},
    )
    p_root, p_track = roots["parent"]
    c_root, c_track = roots["child"]

    # Child project: archived claimed child, finalized intermediate claiming active grandchild, and active claimed child.
    c_grand = _make_record(c_root, c_track, "c-grand-active", project="child", started_at="2026-10-01T00:00:00+00:00")
    em = c_grand.execution_machine
    _make_record(
        c_root, c_track, "c-mid-final", project="child", status="finalized",
        started_at="2026-10-01T00:00:00+00:00",
        resources=[ResourceClaim(kind="worktree", ref=f"{em}/child/c-grand-active", state="active")],
    )
    _make_record(
        c_root, c_track, "c-arch-claimed", project="child", status="archived", checkout=False,
        started_at="2026-10-01T00:00:00+00:00",
    )
    _make_record(
        c_root, c_track, "c-active-claimed", project="child", started_at="2026-10-01T00:00:00+00:00",
    )

    # Parent project: live parent claiming all three child worktrees + passive records with stale pending_handoffs.
    _make_record(
        p_root, p_track, "p-live", project="parent",
        resources=[
            ResourceClaim(kind="worktree", ref=f"{em}/child/c-mid-final", state="active"),
            ResourceClaim(kind="worktree", ref=f"{em}/child/c-arch-claimed", state="active"),
            ResourceClaim(kind="worktree", ref=f"{em}/child/c-active-claimed", state="active"),
            ResourceClaim(kind="worktree", ref=f"{em}/parent/p-arch-claimed", state="active"),
        ],
    )
    _make_record(p_root, p_track, "p-final-mux", project="parent", status="finalized")
    _make_record(p_root, p_track, "p-arch-claimed", project="parent", status="archived", checkout=False)
    passive_handoffs: tuple[tuple[str, tracking.WorktreeStatus], ...] = (
        ("p-arch-handoff", "archived"),
        ("p-final-handoff", "finalized"),
    )
    for wid, status in passive_handoffs:
        rec = _make_record(
            p_root, p_track, wid, project="parent", status=status, checkout=(status == "finalized"),
            started_at="2026-09-01T00:00:00+00:00",
        )
        rec.handoffs = [
            tracking.SessionHandoff(
                ordinal=1, token=f"tok-{wid}", predecessor="sess-old",
                state="pending", opened_at="2026-09-01T00:00:00Z",
            )
        ]
        tracking.save_record(rec, p_track / f"{wid}.yaml")

    for proj in ("parent", "child"):
        rt._test_active_proj[0] = proj  # type: ignore[attr-defined]
        producer.publish_active_project(rt, allow_incremental=False)

    # Parent Tier-1 active sweep: keeps p-live + p-final-mux (live mux), skips archived/finalized stale handoffs & passive claims.
    calls["classified"].clear()
    rt._test_active_proj[0] = "parent"  # type: ignore[attr-defined]
    producer.publish_active_project(rt, allow_incremental=True, sweep_mode="active")
    assert rt.last_publish_was_incremental("parent") is True
    assert set(calls["classified"]) == {"p-live", "p-final-mux"}

    # Child Tier-1 active sweep: skips c-arch-claimed and c-mid-final (passive), but traverses through c-mid-final to c-grand-active!
    calls["classified"].clear()
    rt._test_active_proj[0] = "child"  # type: ignore[attr-defined]
    producer.publish_active_project(rt, allow_incremental=True, sweep_mode="active")
    assert rt.last_publish_was_incremental("child") is True
    assert set(calls["classified"]) == {"c-active-claimed", "c-grand-active"}
    rt.shutdown()


def test_cross_project_native_compute_and_new_child_allocation_stay_incremental_on_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scoped cross-project native_compute and newly-allocated child note_changed must not force full parent sweeps."""
    roots, rt, calls = _setup_env(
        tmp_path, monkeypatch, projects=("parent", "child"), mux_live_ids={"p-owner"},
    )
    p_root, p_track = roots["parent"]
    c_root, c_track = roots["child"]

    c_claimed = _make_record(c_root, c_track, "c-claimed", project="child")
    c_unclaimed = _make_record(c_root, c_track, "c-unclaimed", project="child")
    em = c_claimed.execution_machine
    _make_record(
        p_root, p_track, "p-owner", project="parent",
        resources=[ResourceClaim(kind="worktree", ref=f"{em}/child/c-claimed", state="active")],
    )
    for i in range(6):
        _make_record(p_root, p_track, f"p-idle-{i}", project="parent", started_at="2026-10-01T00:00:00+00:00")
    for proj in ("parent", "child"):
        rt._test_active_proj[0] = proj  # type: ignore[attr-defined]
        producer.publish_active_project(rt, allow_incremental=False)

    resolver = lambda p: "child" if str(c_root) in p or str(c_track) in p else ("parent" if str(p_root) in p or str(p_track) in p else None)
    rt.set_project_resolver(resolver)
    monkeypatch.setattr(rt.native_observations, "compute", lambda *a: {"ok": True})

    # 1. native_compute on an UNCLAIMED child worktree does not bump parent's epoch or untargeted epoch.
    p_ep = rt.publication_epoch("parent")
    p_untargeted_before = rt._project_untargeted_epochs.get("parent", 0)
    rt.native_compute(
        "tracking_write",
        {"verb": "status_disposition_write", "args": {"project": "child", "worktree_id": "c-unclaimed", "worktree_path": c_unclaimed.worktree_path}},
    )
    assert rt.publication_epoch("parent") == p_ep
    assert rt._project_untargeted_epochs.get("parent", 0) == p_untargeted_before

    # 2. native_compute on a CLAIMED child bumps parent's targeted epoch (not untargeted) and publishes 1-of-7 incrementally.
    p_ep = rt.publication_epoch("parent")
    rt.native_compute(
        "tracking_write",
        {"verb": "status_disposition_write", "args": {"project": "child", "worktree_id": "c-claimed", "worktree_path": c_claimed.worktree_path}},
    )
    assert rt.publication_epoch("parent") != p_ep
    assert rt._project_untargeted_epochs.get("parent", 0) == p_untargeted_before
    assert "parent" in rt.take_changed_projects(resolver)
    calls["classified"].clear()
    rt._test_active_proj[0] = "parent"  # type: ignore[attr-defined]
    producer.publish_active_project(rt, allow_incremental=True)
    assert rt.last_publish_was_incremental("parent") is True
    assert set(calls["classified"]) == {"p-owner"}

    # 3. Real end-to-end save_record() -> save_notifications -> resident_push -> note_changed()
    #    for a newly allocated child absent from the child snapshot carries child identity and
    #    never forces an untargeted full sweep of parent (and reuses native_compute's lookup).
    from agent_worktrees import resident_push, worktrees_sweep_tiers
    import threading

    build_calls = 0
    lookup_calls = 0
    orig_build = worktrees_sweep_tiers._build_reverse_claim_index
    orig_lookup = worktrees_sweep_tiers.claiming_parent_paths_for_target

    def spy_build(snaps: Any) -> Any:
        nonlocal build_calls
        build_calls += 1
        return orig_build(snaps)

    def spy_lookup(*a: Any, **kw: Any) -> Any:
        nonlocal lookup_calls
        lookup_calls += 1
        return orig_lookup(*a, **kw)

    monkeypatch.setattr(worktrees_sweep_tiers, "_build_reverse_claim_index", spy_build)
    monkeypatch.setattr(worktrees_sweep_tiers, "claiming_parent_paths_for_target", spy_lookup)
    rt.incremental._reverse_claim_cache = None

    new_child_path = c_root / "c-brand-new"
    new_child_path.mkdir(parents=True, exist_ok=True)
    (new_child_path / ".git").write_text("gitdir: /tmp/fake\n", encoding="utf-8")
    new_child_yaml = c_track / "c-brand-new.yaml"

    def alloc_save(_kind: str, _payload: dict[str, Any]) -> dict[str, Any]:
        rec = tracking.WorktreeRecord(
            worktree_id="c-brand-new",
            branch="worktree/c-brand-new",
            worktree_path=str(new_child_path),
            repo="child",
            machine="test-host",
            platform="linux",
            status="active",
            started_at="2026-12-10T00:00:00+00:00",
            last_resumed_at="",
            resume_count=0,
            completed_at=None,
            title="New Child",
            creation_nonce="nonce-c-brand-new",
        )
        tracking.save_record(rec, new_child_yaml)
        return {"ok": True}

    resident_push.bind(threading.Event(), None, changed=rt.note_changed)
    try:
        monkeypatch.setattr(rt.native_observations, "compute", alloc_save)
        p_ep = rt.publication_epoch("parent")
        p_untargeted_before = rt._project_untargeted_epochs.get("parent", 0)
        # Note: mirrors real create_destination._origin_operation (passes yaml_path, not worktree_path).
        rt.native_compute(
            "tracking_write",
            {"verb": "worktree_allocation", "args": {"yaml_path": str(new_child_yaml)}},
        )
        assert rt._project_untargeted_epochs.get("parent", 0) == p_untargeted_before
        queued = rt.take_changed_projects(resolver)
        assert "child" in queued
        assert "parent" not in queued
        assert rt.publication_epoch("parent") == p_ep
        # native_compute built the reverse-claim cache once and save_record->note_changed reused
        # native_compute's resolved parent_targets without even a second claiming_parent_paths_for_target call.
        assert build_calls == 1
        assert lookup_calls == 1

        # A subsequent standalone save_record() notification on c-brand-new (outside native_compute)
        # still carries worktree_id through save_notifications -> resident_push -> note_changed and
        # reuses the cached reverse graph (zero additional builds).
        tracking.save_record(tracking.load_record(new_child_yaml), new_child_yaml)
        assert rt._project_untargeted_epochs.get("parent", 0) == p_untargeted_before
        assert "parent" not in rt.take_changed_projects(resolver)
        assert build_calls == 1
        assert lookup_calls == 2
    finally:
        resident_push.reset()

    # 4. Unrecognized/relocated/symlink-aliased path with unknown child ID preserves safe parent invalidation.
    relocated_path = str(c_root / "relocated-c-claimed")
    p_ep = rt.publication_epoch("parent")
    rt.note_changed(relocated_path)
    assert rt.publication_epoch("parent") != p_ep
    assert rt._project_untargeted_epochs.get("parent", 0) > p_untargeted_before
    assert "parent" in rt.take_changed_projects(resolver)
    assert build_calls == 1

    # 5. Replacing a snapshot eagerly clears _reverse_claim_cache and triggers one rebuild on next lookup.
    rt._test_active_proj[0] = "child"  # type: ignore[attr-defined]
    producer.publish_active_project(rt, allow_incremental=False)
    assert rt.incremental._reverse_claim_cache is None
    third = worktrees_sweep_tiers.claiming_parent_paths_for_target(
        rt.incremental, "child", c_claimed.worktree_path,
    )
    assert third == {"parent": (str(p_root / "p-owner"),)}
    assert build_calls == 2
    rt.shutdown()


