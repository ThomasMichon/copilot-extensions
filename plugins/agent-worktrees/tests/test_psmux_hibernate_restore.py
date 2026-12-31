"""Strictly-typed Windows regressions for PSMux hibernate-resume restoration."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Literal

import pytest
from agent_remote_driver.mux_observation_types import Observation, Pane

from agent_worktrees import (
    bridge_acquisition_launch,
    config as cfg,
    launch_seed_state,
    mux_session_options,
    project_context,
    psmux_hibernate_restore as restore,
    sessions,
    status_monitor_runtime,
    tracking,
)

HEAD_UUID = "11111111-2222-4333-8444-555555555555"
_RecordStatus = Literal[
    "active", "complete", "completed", "pushed", "finalizing", "finalized", "orphaned", "archived",
]
_RecordKind = Literal["session", "system", "bridge"]
_SessionState = Literal["active", "yielded", "handed-off", "concluded"]


def _make_record(
    tmp_path: Path,
    *,
    worktree_id: str = "demo-wt-1234",
    status: _RecordStatus = "active",
    paused: bool = False,
    mux_live: bool | None = True,
    head_id: str | None = HEAD_UUID,
    session_state: _SessionState = "active",
    ended_at: str | None = None,
    end_reason: str | None = None,
    has_pending_handoff: bool = False,
    pending_seed: str | None = None,
    kind: _RecordKind = "session",
) -> tracking.WorktreeRecord:
    wt_dir = tmp_path / "worktrees" / worktree_id
    wt_dir.mkdir(parents=True, exist_ok=True)
    entry = (
        tracking.SessionEntry(
            session_id=head_id,
            started_at="2026-12-26T00:00:00Z",
            state=session_state,
            ended_at=ended_at,
            activations=[
                tracking.SessionActivation(
                    ordinal=1,
                    started_at="2026-12-26T00:00:00Z",
                    start_recorded_at="2026-12-26T00:00:00Z",
                    ended_at=ended_at,
                    end_reason=end_reason,
                )
            ],
        )
        if head_id
        else None
    )
    handoffs = (
        [
            tracking.SessionHandoff(
                ordinal=1,
                token="handoff-token-1",
                predecessor=HEAD_UUID,
                state="pending",
                opened_at="2026-12-26T00:05:00Z",
            )
        ]
        if has_pending_handoff
        else []
    )
    return tracking.WorktreeRecord(
        worktree_id=worktree_id,
        branch=f"worktree/{worktree_id}",
        worktree_path=str(wt_dir),
        repo="demo",
        machine="demo-host",
        platform="windows",
        status=status,
        started_at="2026-12-26T00:00:00Z",
        last_resumed_at="2026-12-26T00:00:00Z",
        resume_count=1,
        title="Demo worktree",
        completed_at="2026-12-26T02:00:00Z" if status == "finalized" else None,
        paused=paused,
        mux_live=mux_live,
        creation_nonce="0123456789abcdef",
        head_session=head_id,
        head_revision=3,
        sessions=[entry] if entry is not None else [],
        handoffs=handoffs,
        pending_seed=pending_seed,
        kind=kind,
    )


def test_evaluate_worktree_for_restore_enforces_fail_closed_safety_gates(
    tmp_path: Path,
) -> None:
    rec = _make_record(tmp_path)
    kwargs: dict[str, Any] = dict(
        observe_mux=lambda _s: Observation("absent"),
        check_liveness=lambda _sid: "dead",
        has_conversation=lambda _sid: True,
        find_bound_copilots=lambda _w, _p: [],
        find_bridge_worktrees=lambda: set(),
    )

    ok = restore.evaluate_worktree_for_restore(rec, **kwargs)
    assert ok["eligible"] is True
    assert ok["reason"] == "qualified_for_same_head_restore"
    assert ok["head_session_id"] == HEAD_UUID

    # Live orphaned CLI head: MUST NOT kill or duplicate.
    orphaned = restore.evaluate_worktree_for_restore(
        rec, **{**kwargs, "check_liveness": lambda _sid: "live"},
    )
    assert orphaned["eligible"] is False
    assert orphaned["reason"] == "live_orphaned_cli_head"

    # Unverified liveness or mux observation: fail closed.
    assert restore.evaluate_worktree_for_restore(
        rec, **{**kwargs, "check_liveness": lambda _sid: "unknown"},
    )["reason"] == "head_liveness_unverified"
    assert restore.evaluate_worktree_for_restore(
        rec, **{**kwargs, "observe_mux": lambda _s: Observation("unknown", "native-query-unavailable")},
    )["reason"] == "mux_observation_unverified"
    assert restore.evaluate_worktree_for_restore(
        rec, **{**kwargs, "observe_mux": lambda _s: Observation("present", incarnation="$1:100", panes=(Pane("%1", False, True, ""),))},
    )["reason"] == "mux_already_live"

    # Active process/bridge owner or unreadable owner checks: fail closed.
    assert restore.evaluate_worktree_for_restore(
        rec, **{**kwargs, "find_bound_copilots": lambda _w, _p: [{"pid": 999}]},
    )["reason"] == "active_owner_present"
    assert restore.evaluate_worktree_for_restore(
        rec, **{**kwargs, "find_bridge_worktrees": lambda: {rec.worktree_id}},
    )["reason"] == "active_bridge_owner_present"
    assert restore.evaluate_worktree_for_restore(
        rec, **{**kwargs, "find_bridge_worktrees": lambda: (_ for _ in ()).throw(OSError("denied"))},
    )["reason"] == "bridge_owner_unverified"

    # Operator holds, intentional stops, pending handoffs/seeds, no prior live proof.
    assert restore.evaluate_worktree_for_restore(
        _make_record(tmp_path, paused=True), **kwargs,
    )["reason"] == "paused_hold"
    assert restore.evaluate_worktree_for_restore(
        _make_record(tmp_path, ended_at="2026-12-26T01:00:00Z"), **kwargs,
    )["reason"] == "inactive_or_ended_head"
    assert restore.evaluate_worktree_for_restore(
        _make_record(tmp_path, end_reason="normal-exit"), **kwargs,
    )["reason"] == "ended_native_activation"
    assert restore.evaluate_worktree_for_restore(
        _make_record(tmp_path, mux_live=None), **kwargs,
    )["reason"] == "no_prior_live_mux_proof"
    assert restore.evaluate_worktree_for_restore(
        _make_record(tmp_path, mux_live=False), **kwargs,
    )["reason"] == "explicitly_stopped_mux"
    stale_snap = restore.LiveMuxSnapshot(
        worktree_id="demo-wt-1234", project="demo", worktree_path=rec.worktree_path,
        mux_session="wt-demo-wt-1234", session_incarnation="$1:100",
        head_session_id=HEAD_UUID, head_revision=3, creation_nonce="0123456789abcdef",
        observed_at=100.0,
    )
    # Observed absence (mux_live=False) during post-resume settle does NOT block valid pre-resume snapshot.
    assert restore.evaluate_worktree_for_restore(
        _make_record(tmp_path, mux_live=False), snapshot=stale_snap, **kwargs,
    )["eligible"] is True
    # Durable explicit Stop marker DOES refuse even when a pre-resume snapshot exists,
    # including when marker contents are empty/mismatched JSON (fail closed).
    restore.record_explicit_stop("demo-wt-1234", project="demo")
    try:
        assert restore.evaluate_worktree_for_restore(
            _make_record(tmp_path, mux_live=False), snapshot=stale_snap, **kwargs,
        )["reason"] == "explicitly_stopped_mux"
        from agent_worktrees import psmux_restore_store

        marker = psmux_restore_store._stop_marker_path("demo", "demo-wt-1234")
        marker.write_text("{}", encoding="utf-8")
        assert restore.has_explicit_stop("demo-wt-1234", project="demo") is True
        marker.write_text('{"worktree_id": "other"}', encoding="utf-8")
        assert restore.has_explicit_stop("demo-wt-1234", project="demo") is True
    finally:
        restore.clear_explicit_stop("demo-wt-1234", project="demo")
    assert restore.evaluate_worktree_for_restore(
        _make_record(tmp_path, has_pending_handoff=True), **kwargs,
    )["reason"] == "pending_handoff"
    assert restore.evaluate_worktree_for_restore(
        _make_record(tmp_path, pending_seed="pending"), **kwargs,
    )["reason"] == "pending_seed"
    # Authoritative launch-seed.json sidecar with legacy record.pending_seed=None must refuse.
    seed_dir = tmp_path / "seed-tracking"
    seed_dir.mkdir()
    seeded_rec = _make_record(tmp_path, worktree_id="seeded-wt-1234", pending_seed=None)
    seeded_yaml = seed_dir / f"{seeded_rec.worktree_id}.yaml"
    tracking.save_record(seeded_rec, seeded_yaml)
    sidecar = launch_seed_state.state_path(seeded_yaml)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text(
        json.dumps({"version": 1, "seed_id": "s1", "kind": "resume", "text": "hello", "revision": 1}),
        encoding="utf-8",
    )
    assert restore.evaluate_worktree_for_restore(
        seeded_rec, yaml_path=seeded_yaml, **kwargs,
    )["reason"] == "pending_seed"
    # Corrupt launch-seed.json sidecar fails closed.
    sidecar.write_text("{corrupt", encoding="utf-8")
    assert restore.evaluate_worktree_for_restore(
        seeded_rec, yaml_path=seeded_yaml, **kwargs,
    )["reason"] == "pending_seed_unverified"
    assert restore.evaluate_worktree_for_restore(
        _make_record(tmp_path, status="finalized"), **kwargs,
    )["reason"] == "terminal_worktree"
    assert restore.evaluate_worktree_for_restore(
        _make_record(tmp_path, kind="system"), **kwargs,
    )["reason"] == "managed_kind_excluded"
    assert restore.evaluate_worktree_for_restore(
        rec, **{**kwargs, "has_conversation": lambda _sid: False},
    )["reason"] == "missing_native_conversation"


def test_restore_worktree_mux_is_idempotent_and_never_retries_uncertain_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracking_dir = tmp_path / "tracking"
    tracking_dir.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_kw: tracking_dir)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_kw: object())
    monkeypatch.setattr(tracking, "_repo_for_record", lambda _c, _r: object())
    monkeypatch.setattr(
        bridge_acquisition_launch, "launch_fence", lambda _repo, _p, **_kw: nullcontext(),
    )

    rec = _make_record(tmp_path, worktree_id="idem-wt-1234")
    tracking.save_record(rec, tracking_dir / f"{rec.worktree_id}.yaml")

    store = restore.RestoreReceiptStore(tmp_path / "receipts")
    launches: list[tuple[str, str]] = []

    def ok_launcher(_cfg: Any, record: tracking.WorktreeRecord, head_id: str) -> dict[str, Any]:
        launches.append((record.worktree_id, head_id))
        return {"ok": True, "created": True, "session": f"wt-{record.worktree_id}"}

    common: dict[str, Any] = dict(
        resume_epoch=777000,
        receipts=store,
        observe_mux=lambda _s: Observation("absent"),
        check_liveness=lambda _sid: "dead",
        has_conversation=lambda _sid: True,
        find_bound_copilots=lambda _w, _p: [],
        find_bridge_worktrees=lambda: set(),
        launcher=ok_launcher,
        confirm_native_start=lambda _m, _h: (True, "restored"),
    )

    # Dry-run writes no receipt and launches nothing.
    preview = restore.restore_worktree_mux(rec.worktree_id, dry_run=True, **common)
    assert preview["ok"] is True and preview["dry_run"] is True and preview["restored"] is False
    assert launches == []
    assert store.get(rec.worktree_id, HEAD_UUID, 777000) is None

    # Real restore launches once and records durable receipt.
    first = restore.restore_worktree_mux(rec.worktree_id, dry_run=False, **common)
    assert first["ok"] is True and first["restored"] is True
    assert launches == [(rec.worktree_id, HEAD_UUID)]

    # Repeated recovery for the same resume epoch is an idempotent no-op.
    second = restore.restore_worktree_mux(rec.worktree_id, dry_run=False, **common)
    assert second["already_attempted"] is True and second["prior_state"] == "restored"
    assert len(launches) == 1

    # Uncertain launch in a new resume epoch is recorded and never blindly retried.
    def failing_launcher(_cfg: Any, _record: tracking.WorktreeRecord, _head_id: str) -> dict[str, Any]:
        launches.append(("uncertain", HEAD_UUID))
        raise TimeoutError("mux client timed out")

    failed = restore.restore_worktree_mux(
        rec.worktree_id, dry_run=False, **{**common, "resume_epoch": 888000, "launcher": failing_launcher},
    )
    assert failed["ok"] is False and failed["restored"] is False
    assert store.get(rec.worktree_id, HEAD_UUID, 888000)["state"] == "uncertain"  # type: ignore[index]

    retry = restore.restore_worktree_mux(
        rec.worktree_id, dry_run=False, **{**common, "resume_epoch": 888000},
    )
    assert retry["ok"] is False and retry["already_attempted"] is True
    assert retry["prior_state"] == "uncertain"
    assert len(launches) == 2

    # Pane created, but deferred setup/admission fails before native head becomes live:
    # receipt must stay "uncertain" (never marked "restored") and report ok=False, pane_created=True.
    pane_fail = restore.restore_worktree_mux(
        rec.worktree_id,
        dry_run=False,
        **{
            **common,
            "resume_epoch": 778000,
            "confirm_native_start": None,
            "observe_mux": lambda _s: Observation("absent"),
        },
    )
    assert pane_fail["ok"] is False and pane_fail["restored"] is False
    assert pane_fail.get("pane_created") is True
    assert pane_fail["reason"] == "pane_exited_before_native_start"
    assert store.get(rec.worktree_id, HEAD_UUID, 778000)["state"] == "uncertain"  # type: ignore[index]

    # Stop marker arriving after eligibility check must NOT be cleared by restore_worktree_mux.
    def launcher_races_stop(_cfg: Any, record: tracking.WorktreeRecord, head_id: str) -> dict[str, Any]:
        restore.record_explicit_stop(record.worktree_id, project=record.repo)
        return {"ok": True, "created": True, "session": f"wt-{record.worktree_id}", "head": head_id}

    try:
        restore.restore_worktree_mux(
            rec.worktree_id,
            dry_run=False,
            **{**common, "resume_epoch": 779000, "launcher": launcher_races_stop},
        )
        assert restore.has_explicit_stop(rec.worktree_id, project=rec.repo) is True
    finally:
        restore.clear_explicit_stop(rec.worktree_id, project=rec.repo)

    # Corrupt receipt file fails closed without overwriting or launching.
    corrupt_path = store.entry_path(rec.worktree_id, HEAD_UUID, 999000)
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_path.write_text("{corrupt-json", encoding="utf-8")
    corrupt_res = restore.restore_worktree_mux(
        rec.worktree_id, dry_run=False, **{**common, "resume_epoch": 999000},
    )
    assert corrupt_res["ok"] is False and corrupt_res["reason"] == "receipt_store_unavailable"
    assert corrupt_path.read_text(encoding="utf-8") == "{corrupt-json"
    assert len(launches) == 3

    # Concurrent reservations across distinct keys preserve all entries; same-key admits exactly one.
    with ThreadPoolExecutor(max_workers=6) as pool:
        same_key = list(pool.map(
            lambda _i: store.reserve_uncertain("race-wt", HEAD_UUID, 12345)[0],
            range(6),
        ))
        distinct = list(pool.map(
            lambda i: store.reserve_uncertain(f"wt-{i}", HEAD_UUID, 54321)[0],
            range(6),
        ))
    assert same_key.count(True) == 1
    assert all(distinct)
    for i in range(6):
        found = store.get(f"wt-{i}", HEAD_UUID, 54321)
        assert found is not None and found["state"] == "uncertain"


def test_resident_psmux_resume_restorer_wires_native_sweep_caches_and_runs_off_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracking_dir = tmp_path / "tracking"
    tracking_dir.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_kw: tracking_dir)
    rec = _make_record(tmp_path, worktree_id="wake-wt-5678")
    tracking.save_record(rec, tracking_dir / f"{rec.worktree_id}.yaml")
    monkeypatch.delenv("AGENT_WORKTREES_PSMUX_RESTORE", raising=False)

    # Non-PSMux / non-Windows hosts do not create a resident restorer.
    monkeypatch.setattr(sys, "platform", "linux")
    assert restore.create_monitor_restorer("tmux") is None
    monkeypatch.setattr(sys, "platform", "win32")
    assert restore.create_monitor_restorer("tmux") is None
    assert restore.create_monitor_restorer("psmux") is not None

    now = [100.0]
    sleep_bias = [0]
    restored_calls: list[tuple[str, str | None, int]] = []
    yaml_loads = [0]
    real_load = tracking.load_record

    def counting_load(path: Path) -> tracking.WorktreeRecord:
        yaml_loads[0] += 1
        return real_load(path)

    monkeypatch.setattr(tracking, "load_record", counting_load)

    def fake_restore(
        worktree_id: str, *, project: str | None = None, resume_epoch: int, **_kwargs: Any,
    ) -> dict[str, Any]:
        restored_calls.append((worktree_id, project, resume_epoch))
        return {"ok": True, "restored": True, "worktree_id": worktree_id}

    restorer = restore.ResidentPsmuxResumeRestorer(
        sleep_bias_reader=lambda: sleep_bias[0],
        clock=lambda: now[0],
        settle_delay_s=10.0,
        receipts=restore.RestoreReceiptStore(tmp_path / "receipts"),
        restore_fn=fake_restore,
    )
    managed_cache = {
        "k1": {
            "project": "demo",
            "worktree_id": "wake-wt-5678",
            "mux_session": "wt-wake-wt-5678",
            "session_incarnation": "$1:100",
            "live": True,
        }
    }

    # Native PSMux publish_mux_observation feeds catalog_observer directly (never pane_observer).
    observed_catalog: list[set[str]] = []
    catalog_cb = restore.monitor_catalog_observer(
        lambda names: observed_catalog.append(names),
        restorer,
        managed_mux_cache=managed_cache,
        session_projects={},
    )
    monkeypatch.setattr(sessions, "_is_psmux", lambda _m: True)
    served = status_monitor_runtime.publish_mux_observation(
        "psmux.exe",
        {"wt-wake-wt-5678": (0, "$1:100")},
        catalog_cb,
        lambda: None,
        None,
    )
    assert served == 1
    assert observed_catalog == [{"wt-wake-wt-5678"}]
    assert yaml_loads[0] == 1

    # Repeated sweep with unchanged incarnation reuses cached snapshot (zero extra YAML reads).
    status_monitor_runtime.publish_mux_observation(
        "psmux.exe",
        {"wt-wake-wt-5678": (0, "$1:100")},
        catalog_cb,
        lambda: None,
        None,
    )
    assert yaml_loads[0] == 1

    # Baseline SleepTimeBias = 0 -> no due candidate yet.
    assert restorer.take_due_candidate("psmux.exe", managed_mux_cache=managed_cache) is None
    assert restored_calls == []

    # Hibernate-resume occurs: SleepTimeBias jumps by 30 minutes (1800s in 100ns ticks).
    now[0] = 200.0
    sleep_bias[0] = 1800 * 10_000_000
    assert restorer.take_due_candidate("psmux.exe", managed_mux_cache=managed_cache) is None
    now[0] = 206.0
    assert restorer.take_due_candidate("psmux.exe", managed_mux_cache=managed_cache) is None

    # Past settle window (t=210.5s): take_due_candidate pops under lock WITHOUT invoking restore_fn.
    now[0] = 210.5
    due = restorer.take_due_candidate("psmux.exe", managed_mux_cache=managed_cache)
    assert due is not None and due.snapshot.worktree_id == "wake-wt-5678"
    assert due.snapshot.project == "demo"
    assert restored_calls == []

    # Off-lock execution restores once with explicit project context.
    outcome = restorer.execute_candidate(due)
    assert outcome is not None and outcome["restored"] is True
    assert restored_calls == [("wake-wt-5678", "demo", 1800 * 10_000_000)]

    # Steady-state ticks do zero work; killswitch skips observe_live_mux and take_due_candidate.
    now[0] = 240.0
    assert restorer.take_due_candidate("psmux.exe", managed_mux_cache=managed_cache) is None
    monkeypatch.setenv("AGENT_WORKTREES_PSMUX_RESTORE", "0")
    restorer.observe_live_mux({"wt-other-9999"}, managed_mux_cache=managed_cache)
    assert yaml_loads[0] == 1
    now[0] = 300.0
    sleep_bias[0] = 3600 * 10_000_000
    assert restorer.take_due_candidate("psmux.exe", managed_mux_cache=managed_cache) is None
    assert len(restored_calls) == 1


def test_unmanaged_path_lookup_handoff_invalidation_and_project_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracking_dir = tmp_path / "tracking-other"
    tracking_dir.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_kw: tracking_dir)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_kw: object())
    monkeypatch.setattr(tracking, "_repo_for_record", lambda _c, _r: object())
    monkeypatch.setattr(
        bridge_acquisition_launch, "launch_fence", lambda _repo, _p, **_kw: nullcontext(),
    )
    monkeypatch.delenv("AGENT_WORKTREES_PSMUX_RESTORE", raising=False)

    rec = _make_record(tmp_path, worktree_id="unmanaged-wt-42", mux_live=True)
    rec.repo = "other-proj"
    yaml_path = tracking_dir / f"{rec.worktree_id}.yaml"
    tracking.save_record(rec, yaml_path)

    now = [100.0]
    sleep_bias = [0]
    restorer = restore.ResidentPsmuxResumeRestorer(
        sleep_bias_reader=lambda: sleep_bias[0],
        clock=lambda: now[0],
        settle_delay_s=5.0,
        receipts=restore.RestoreReceiptStore(tmp_path / "receipts"),
    )
    norm_path = sessions._normalize_path(rec.worktree_path)

    # Finding 2 (Pass 2): unmanaged session (no Manager cache) resolves via session_paths + path-keyed session_projects.
    restorer.observe_live_mux(
        {"wt-unmanaged-wt-42"},
        managed_mux_cache={},
        session_paths={"wt-unmanaged-wt-42": rec.worktree_path},
        session_projects={norm_path: "other-proj"},
    )
    assert "unmanaged-wt-42" in restorer._tracked_live
    assert restorer._tracked_live["unmanaged-wt-42"].head_session_id == HEAD_UUID
    assert restorer._tracked_live["unmanaged-wt-42"].project == "other-proj"

    # Finding 3 (Pass 2): handoff advances head_session/head_revision while keeping same mux incarnation.
    successor_uuid = "22222222-3333-4444-8555-666666666666"
    rec.head_session = successor_uuid
    rec.head_revision = 4
    assert rec.sessions is not None
    rec.sessions.append(
        tracking.SessionEntry(
            session_id=successor_uuid,
            started_at="2026-12-26T00:10:00Z",
            state="active",
            activations=[
                tracking.SessionActivation(
                    ordinal=1,
                    started_at="2026-12-26T00:10:00Z",
                    start_recorded_at="2026-12-26T00:10:00Z",
                )
            ],
        )
    )
    tracking.save_record(rec, yaml_path)

    # Same live mux name & incarnation, but tracking YAML stat changed -> snapshot refreshes to successor head.
    now[0] = 120.0
    restorer.observe_live_mux(
        {"wt-unmanaged-wt-42"},
        managed_mux_cache={},
        session_paths={"wt-unmanaged-wt-42": rec.worktree_path},
        session_projects={norm_path: "other-proj"},
    )
    snap = restorer._tracked_live["unmanaged-wt-42"]
    assert snap.head_session_id == successor_uuid
    assert snap.head_revision == 4

    # Finding 4 (Pass 2): restore_worktree_mux runs inside project_context.project_scope(snapshot.project).
    observed_projects: list[str | None] = []

    def scoped_launcher(_cfg: Any, _rec: tracking.WorktreeRecord, head_id: str) -> dict[str, Any]:
        observed_projects.append(project_context.active_project(None))
        return {"ok": True, "created": True, "session": f"wt-{_rec.worktree_id}", "head": head_id}

    with project_context.project_scope("ambient-proj"):
        res = restore.restore_worktree_mux(
            rec.worktree_id,
            resume_epoch=9000,
            project=snap.project,
            snapshot=snap,
            receipts=restore.RestoreReceiptStore(tmp_path / "receipts"),
            observe_mux=lambda _s: Observation("absent"),
            check_liveness=lambda _sid: "dead",
            has_conversation=lambda _sid: True,
            find_bound_copilots=lambda _w, _p: [],
            find_bridge_worktrees=lambda: set(),
            launcher=scoped_launcher,
            confirm_native_start=lambda _m, _h: (True, "restored"),
        )
        assert project_context.active_project(None) == "ambient-proj"
    assert res["ok"] is True and res["restored"] is True
    assert res["head_session_id"] == successor_uuid
    assert observed_projects == ["other-proj"]


def test_pre_resume_stop_prunes_snapshot_and_strict_owner_check_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import reclaim
    from agent_worktrees.push_timeout import ObservationUnavailable

    tracking_dir = tmp_path / "tracking-prune"
    tracking_dir.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_kw: tracking_dir)
    monkeypatch.delenv("AGENT_WORKTREES_PSMUX_RESTORE", raising=False)

    rec = _make_record(tmp_path, worktree_id="prune-wt-1", mux_live=True)
    tracking.save_record(rec, tracking_dir / f"{rec.worktree_id}.yaml")

    # Finding 3 (Pass 3): session disappears on a pre-resume sweep -> pruned from _tracked_live.
    now = [100.0]
    sleep_bias = [0]
    restorer = restore.ResidentPsmuxResumeRestorer(
        sleep_bias_reader=lambda: sleep_bias[0],
        clock=lambda: now[0],
        settle_delay_s=5.0,
        receipts=restore.RestoreReceiptStore(tmp_path / "receipts"),
    )
    managed = {
        "k1": {
            "project": "demo", "worktree_id": "prune-wt-1",
            "mux_session": "wt-prune-wt-1", "session_incarnation": "$1:100", "live": True,
        }
    }
    assert restorer.take_due_candidate("psmux.exe", managed_mux_cache=managed) is None
    # Stop marker arriving before observe_live_mux must NOT be cleared merely by a live mux catalog entry.
    restore.record_explicit_stop("prune-wt-1", project="demo")
    try:
        restorer.observe_live_mux({"wt-prune-wt-1"}, managed_mux_cache=managed)
        assert restore.has_explicit_stop("prune-wt-1", project="demo") is True
    finally:
        restore.clear_explicit_stop("prune-wt-1", project="demo")
    assert "prune-wt-1" in restorer._tracked_live

    # Normal pre-resume sweep without wt-prune-wt-1 prunes the stopped session.
    now[0] = 130.0
    restorer.observe_live_mux(set(), managed_mux_cache={})
    assert "prune-wt-1" not in restorer._tracked_live

    # Later hibernate-resume does NOT queue the pre-resume-stopped worktree.
    now[0] = 200.0
    sleep_bias[0] = 600 * 10_000_000
    assert restorer.take_due_candidate("psmux.exe", managed_mux_cache={}) is None
    now[0] = 210.0
    assert restorer.take_due_candidate("psmux.exe", managed_mux_cache={}) is None

    # Finding 2 (Pass 3): default owner check runs strict=True with registered session_ids and fails closed.
    strict_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(reclaim, "build_process_table", lambda: {1: {"ppid": 0, "name": "system"}})

    def strict_unavailable(**kw: Any) -> list[dict[str, Any]]:
        strict_calls.append(kw)
        if kw.get("strict"):
            raise ObservationUnavailable("unreadable lock")
        return []

    monkeypatch.setattr(reclaim, "resolve_bound_copilots", strict_unavailable)
    res = restore.evaluate_worktree_for_restore(
        rec,
        observe_mux=lambda _s: Observation("absent"),
        check_liveness=lambda _sid: "dead",
        has_conversation=lambda _sid: True,
        find_bridge_worktrees=lambda: set(),
    )
    assert res["eligible"] is False
    assert res["reason"] == "process_owner_unverified"
    assert any(call.get("strict") is True and call.get("session_ids") == [HEAD_UUID] for call in strict_calls)


@pytest.mark.skipif(sys.platform != "win32", reason="pane-wrapper.ps1 runs on Windows")
def test_managed_pane_wrapper_propagates_nonzero_exit_for_remain_on_exit_failed(
    tmp_path: Path,
) -> None:
    import shutil

    pwsh = shutil.which("pwsh.exe") or shutil.which("pwsh")
    if not pwsh:
        pytest.skip("pwsh required")
    wrapper = Path(__file__).resolve().parents[3] / "worktree-manager" / "bin" / "pane-wrapper.ps1"
    env = {
        **dict(os.environ),
        "WORKTREE_PANE_WAIT_TIMEOUT": "0",
        "WORKTREE_PANE_MIN_RUNTIME": "0",
        "WORKTREE_NO_PANE_JOB": "1",
    }
    env.pop("TMUX", None)
    env.pop("PSMUX_SESSION", None)

    # Inside a managed mux pane (-AwMuxSession): child exit 7 propagates rc=7 for remain-on-exit failed.
    failed = subprocess.run(
        [pwsh, "-NoProfile", "-NoLogo", "-File", str(wrapper),
         "-AwMuxSession", "wt-demo-remain", "cmd.exe", "/c", "exit 7"],
        cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
    )
    assert failed.returncode == 7

    # Clean exit 0 inside a managed mux pane still exits 0.
    clean = subprocess.run(
        [pwsh, "-NoProfile", "-NoLogo", "-File", str(wrapper),
         "-AwMuxSession", "wt-demo-remain", "cmd.exe", "/c", "exit 0"],
        cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
    )
    assert clean.returncode == 0

    # Standalone (no mux context) preserves legacy exit 0 on child failure.
    standalone = subprocess.run(
        [pwsh, "-NoProfile", "-NoLogo", "-File", str(wrapper), "cmd.exe", "/c", "exit 7"],
        cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
    )
    assert standalone.returncode == 0


def test_launch_same_head_restore_routes_through_final_launch_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from agent_worktrees import handoff_cli, launch_seed_exec, session_driver, session_model_state

    tracking_dir = tmp_path / "tracking-admit"
    tracking_dir.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_kw: tracking_dir)
    rec = _make_record(tmp_path, worktree_id="admit-wt-1")
    yaml_path = tracking_dir / f"{rec.worktree_id}.yaml"
    tracking.save_record(rec, yaml_path)

    deferred_calls: list[dict[str, Any]] = []
    mux_calls: list[list[str]] = []

    monkeypatch.setattr(handoff_cli, "_preflight_launch", lambda *_a, **_kw: SimpleNamespace(error=None))
    monkeypatch.setattr(session_model_state, "record_selection", lambda *_a, **_kw: None)
    monkeypatch.setattr(handoff_cli, "_build_launch_cmd", lambda *_a, **_kw: ["copilot", "--allow-all"])
    monkeypatch.setattr(handoff_cli, "_repo_session_env", lambda *_a, **_kw: {})
    monkeypatch.setattr(handoff_cli, "_build_env", lambda *_a, **_kw: {"DEMO": "1"})
    monkeypatch.setattr(session_driver, "apply_saved", lambda *_a, **_kw: None)

    def fake_deferred(cmd: list[str], path: Path, **kw: Any) -> list[str]:
        deferred_calls.append({"cmd": cmd, "path": path, **kw})
        return ["pwsh", "-File", "admitted-launch.ps1", "--", *cmd]

    def fake_mux_new(_wt: str, _wd: str, cmd: list[str], _env: dict[str, str]) -> dict[str, Any]:
        mux_calls.append(cmd)
        return {"ok": True, "created": True, "session": "wt-admit-wt-1"}

    monkeypatch.setattr(launch_seed_exec, "deferred_command", fake_deferred)
    monkeypatch.setattr(sessions, "mux_new_session", fake_mux_new)

    result = restore._launch_same_head_restore(object(), rec, HEAD_UUID)  # type: ignore[arg-type]
    assert result["ok"] is True
    assert len(deferred_calls) == 1
    assert deferred_calls[0]["path"] == yaml_path
    assert deferred_calls[0]["admission_only"] is True
    assert deferred_calls[0]["native_resume_session"] == HEAD_UUID
    assert deferred_calls[0]["mux"] is True
    assert mux_calls and mux_calls[0][:3] == ["pwsh", "-File", "admitted-launch.ps1"]


def test_final_native_resume_admission_allows_own_setup_pane_and_refuses_foreign_or_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from agent_worktrees import agent_policy, launch_seed_exec, retained_native_resume, session_liveness

    tracking_dir = tmp_path / "tracking-own-pane"
    tracking_dir.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_kw: tracking_dir)
    rec = _make_record(tmp_path, worktree_id="pane-admit-1")
    yaml_path = tracking_dir / f"{rec.worktree_id}.yaml"
    tracking.save_record(rec, yaml_path)

    monkeypatch.setattr(agent_policy, "require", lambda _p: None)
    monkeypatch.setattr(retained_native_resume, "require_record", lambda _r, _s: None)
    monkeypatch.setattr(session_liveness, "session_liveness", lambda _s: "dead")
    monkeypatch.setattr(sessions, "has_mux_session", lambda _wt: True)
    monkeypatch.setattr(sessions, "mux_active_pane", lambda _wt: "%1")
    monkeypatch.setattr(
        sessions, "verify_worktree_active",
        lambda _r: SimpleNamespace(
            probes_ok=True, mux_probe_ok=True, live_session_ids=[], bare=False, mux_live=True,
        ),
    )

    # Inside the restoration's own newly created setup pane (%1 on wt-pane-admit-1): admission SUCCEEDS.
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setenv("PSMUX_SESSION", "wt-pane-admit-1")
    admitted = launch_seed_exec._prepare(
        yaml_path, ["copilot", "--resume", HEAD_UUID],
        invoke=False, seed_id=None, admission_only=True,
        native_resume_session=HEAD_UUID, automatic_restore=True,
    )
    assert isinstance(admitted, launch_seed_exec.PreparedLaunch)

    # Identical pane ID (%1) on a DIFFERENT server (wt-other-server): REFUSED.
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setenv("PSMUX_SESSION", "wt-other-server")
    foreign_server = launch_seed_exec._prepare(
        yaml_path, ["copilot", "--resume", HEAD_UUID],
        invoke=False, seed_id=None, admission_only=True,
        native_resume_session=HEAD_UUID, automatic_restore=True,
    )
    assert isinstance(foreign_server, int) and foreign_server != 0

    # Foreign pane (%9 != %1) on the same server: REFUSED.
    monkeypatch.setenv("TMUX_PANE", "%9")
    monkeypatch.setenv("PSMUX_SESSION", "wt-pane-admit-1")
    foreign = launch_seed_exec._prepare(
        yaml_path, ["copilot", "--resume", HEAD_UUID],
        invoke=False, seed_id=None, admission_only=True,
        native_resume_session=HEAD_UUID, automatic_restore=True,
    )
    assert isinstance(foreign, int) and foreign != 0

    # Automatic restore refuses paused or explicitly stopped worktrees, while EXPLICIT
    # user resume (automatic_restore=False) remains allowed (paused is informational).
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setenv("PSMUX_SESSION", "wt-pane-admit-1")
    rec.paused = True
    tracking.save_record(rec, yaml_path)
    paused_auto = launch_seed_exec._prepare(
        yaml_path, ["copilot", "--resume", HEAD_UUID],
        invoke=False, seed_id=None, admission_only=True,
        native_resume_session=HEAD_UUID, automatic_restore=True,
    )
    assert isinstance(paused_auto, int) and paused_auto != 0
    paused_explicit = launch_seed_exec._prepare(
        yaml_path, ["copilot", "--resume", HEAD_UUID],
        invoke=False, seed_id=None, admission_only=True,
        native_resume_session=HEAD_UUID, automatic_restore=False,
    )
    assert isinstance(paused_explicit, launch_seed_exec.PreparedLaunch)

    rec.paused = False
    tracking.save_record(rec, yaml_path)
    restore.record_explicit_stop("pane-admit-1", project="demo")
    try:
        stopped_auto = launch_seed_exec._prepare(
            yaml_path, ["copilot", "--resume", HEAD_UUID],
            invoke=False, seed_id=None, admission_only=True,
            native_resume_session=HEAD_UUID, automatic_restore=True,
        )
        assert isinstance(stopped_auto, int) and stopped_auto != 0
        stopped_explicit = launch_seed_exec._prepare(
            yaml_path, ["copilot", "--resume", HEAD_UUID],
            invoke=False, seed_id=None, admission_only=True,
            native_resume_session=HEAD_UUID, automatic_restore=False,
        )
        assert isinstance(stopped_explicit, launch_seed_exec.PreparedLaunch)
        # Preparation alone (before actual spawn) must NOT clear the Stop marker.
        assert restore.has_explicit_stop("pane-admit-1", project="demo") is True
        # Refused admission (e.g. pending_seed set) leaves the Stop marker intact.
        rec.pending_seed = "staged"
        tracking.save_record(rec, yaml_path)
        refused_pending = launch_seed_exec._prepare(
            yaml_path, ["copilot", "--resume", HEAD_UUID],
            invoke=False, seed_id=None, admission_only=True,
            native_resume_session=HEAD_UUID, automatic_restore=False,
        )
        assert isinstance(refused_pending, int) and refused_pending != 0
        assert restore.has_explicit_stop("pane-admit-1", project="demo") is True
        rec.pending_seed = None
        tracking.save_record(rec, yaml_path)

        # Ordinary explicit Resume (omitting native_resume_session) clears only a PRIOR Stop
        # after Popen succeeds, while preserving any newer concurrent Stop.
        from agent_worktrees import worktree_lifecycle

        monkeypatch.setattr(
            subprocess, "Popen",
            lambda *_a, **_kw: SimpleNamespace(pid=4321, wait=lambda: 0),
        )
        monkeypatch.setattr(
            "agent_worktrees.session_shell.startup_command",
            lambda argv, **_kw: argv,
        )
        monkeypatch.setattr(worktree_lifecycle, "guard", lambda _p: nullcontext())
        rc_ord = launch_seed_exec._launch(
            yaml_path, ["pwsh", "-File", "default-setup.ps1"],
            invoke=False, seed_id=None, admission_only=True,
            native_resume_session=None, automatic_restore=False,
        )
        assert rc_ord == 0
        assert restore.has_explicit_stop("pane-admit-1", project="demo") is False

        # Newer concurrent Stop arriving after launch started is preserved.
        def popen_races_stop(*_a: Any, **_kw: Any) -> Any:
            restore.record_explicit_stop("pane-admit-1", project="demo")
            return SimpleNamespace(pid=4322, wait=lambda: 0)

        monkeypatch.setattr(subprocess, "Popen", popen_races_stop)
        rc_race = launch_seed_exec._launch(
            yaml_path, ["pwsh", "-File", "default-setup.ps1"],
            invoke=False, seed_id=None, admission_only=True,
            native_resume_session=None, automatic_restore=False,
        )
        assert rc_race == 0
        assert restore.has_explicit_stop("pane-admit-1", project="demo") is True
    finally:
        restore.clear_explicit_stop("pane-admit-1", project="demo")

    new_head = "99999999-8888-4777-8666-555555555555"
    rec.head_session = new_head
    rec.head_revision = 4
    assert rec.sessions is not None
    rec.sessions.append(
        tracking.SessionEntry(
            session_id=new_head,
            started_at="2026-12-26T00:15:00Z",
            state="active",
            activations=[
                tracking.SessionActivation(
                    ordinal=1,
                    started_at="2026-12-26T00:15:00Z",
                    start_recorded_at="2026-12-26T00:15:00Z",
                )
            ],
        )
    )
    tracking.save_record(rec, yaml_path)
    changed_head = launch_seed_exec._prepare(
        yaml_path, ["copilot", "--resume", HEAD_UUID],
        invoke=False, seed_id=None, admission_only=True,
        native_resume_session=HEAD_UUID, automatic_restore=True,
    )
    assert isinstance(changed_head, int) and changed_head != 0
    # Native deregistration (ended_at / end_reason) arriving between eligibility and final
    # automatic admission must be refused even when resolved_head_session is unchanged.
    rec.head_session = HEAD_UUID
    rec.head_revision = 5
    assert rec.sessions is not None
    rec.sessions[0].ended_at = "2026-12-26T00:20:00Z"
    rec.sessions[0].activations[0].ended_at = "2026-12-26T00:20:00Z"
    rec.sessions[0].activations[0].end_reason = "normal-exit"
    tracking.save_record(rec, yaml_path)
    deregistered_auto = launch_seed_exec._prepare(
        yaml_path, ["copilot", "--resume", HEAD_UUID],
        invoke=False, seed_id=None, admission_only=True,
        native_resume_session=HEAD_UUID, automatic_restore=True,
    )
    assert isinstance(deregistered_auto, int) and deregistered_auto != 0
    # Explicit user resume of the same session remains allowed.
    deregistered_explicit = launch_seed_exec._prepare(
        yaml_path, ["copilot", "--resume", HEAD_UUID],
        invoke=False, seed_id=None, admission_only=True,
        native_resume_session=HEAD_UUID, automatic_restore=False,
    )
    assert isinstance(deregistered_explicit, launch_seed_exec.PreparedLaunch)

    # Verify deferred_command routes automatic_restore through _native_setup_command
    # (carrying -LaunchAutomaticRestore / --launch-automatic-restore to default-setup).
    seen_native: list[dict[str, Any]] = []

    def capture_native(cmd: list[str], path: Path, **kw: Any) -> list[str]:
        seen_native.append({"cmd": cmd, "path": path, **kw})
        return [*cmd, "-LaunchAutomaticRestore"]

    monkeypatch.setattr(launch_seed_exec, "_native_setup_command", capture_native)
    built = launch_seed_exec.deferred_command(
        ["pwsh", "-File", "default-setup.ps1"],
        yaml_path,
        admission_only=True,
        native_resume_session=HEAD_UUID,
        automatic_restore=True,
        mux=True,
    )
    assert len(seen_native) == 1 and seen_native[0]["automatic_restore"] is True
    assert "-LaunchAutomaticRestore" in built

    # Legacy setup without native post-setup admission must fail closed for automatic restoration.
    monkeypatch.setattr(launch_seed_exec, "_native_setup_command", lambda *_a, **_kw: None)
    with pytest.raises(ValueError, match="native post-setup admission"):
        launch_seed_exec.deferred_command(
            ["pwsh", "-File", "tools/setup/setup.ps1"],
            yaml_path,
            admission_only=True,
            native_resume_session=HEAD_UUID,
            automatic_restore=True,
            mux=True,
        )

    # Cross-project hard Stop records the Stop marker under the owning project (not ambient).
    other_root = tmp_path / "other-owner" / "worktrees"
    other_root.mkdir(parents=True)
    other_rec = _make_record(tmp_path, worktree_id="xproj-stop-1")
    other_rec.repo = "other-owner"
    tracking.save_record(other_rec, other_root / "xproj-stop-1.yaml")
    monkeypatch.setattr(tracking, "_owning_tracking_dir", lambda _wid, repo=None: other_root)
    monkeypatch.setattr(tracking, "stamp_mux_live", lambda *_a, **_kw: None)
    try:
        with project_context.project_scope("ambient-proj"):
            sessions._stamp_mux_live_quiet("xproj-stop-1", False)
        assert restore.has_explicit_stop("xproj-stop-1", project="other-owner") is True
        assert restore.has_explicit_stop("xproj-stop-1", project="ambient-proj") is False
    finally:
        restore.clear_explicit_stop("xproj-stop-1", project="other-owner")


def test_governance_deferral_requeues_restore_candidate_until_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import loop_governance

    class _Deferred(Exception):
        pass

    tracking_dir = tmp_path / "tracking-gov"
    tracking_dir.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_kw: tracking_dir)
    monkeypatch.delenv("AGENT_WORKTREES_PSMUX_RESTORE", raising=False)
    rec = _make_record(tmp_path, worktree_id="gov-wt-1", mux_live=True)
    tracking.save_record(rec, tracking_dir / f"{rec.worktree_id}.yaml")

    now = [100.0]
    bias = [0]
    restored: list[tuple[str, int]] = []

    def fake_restore(wid: str, *, resume_epoch: int, **_kw: Any) -> dict[str, Any]:
        restored.append((wid, resume_epoch))
        return {"ok": True, "restored": True}

    restorer = restore.ResidentPsmuxResumeRestorer(
        sleep_bias_reader=lambda: bias[0],
        clock=lambda: now[0],
        settle_delay_s=5.0,
        receipts=restore.RestoreReceiptStore(tmp_path / "receipts"),
        restore_fn=fake_restore,
    )
    managed = {
        "k1": {
            "project": "demo", "worktree_id": "gov-wt-1",
            "mux_session": "wt-gov-wt-1", "session_incarnation": "$1:100", "live": True,
        }
    }
    assert restorer.take_due_candidate("psmux.exe", managed_mux_cache=managed) is None
    restorer.observe_live_mux({"wt-gov-wt-1"}, managed_mux_cache=managed)
    now[0] = 200.0
    bias[0] = 900 * 10_000_000
    assert restorer.take_due_candidate("psmux.exe", managed_mux_cache=managed) is None
    # Pending restoration during the settle window advertises resident demand to block idle retirement.
    assert restorer.has_demand is True
    now[0] = 210.0
    due = restorer.take_due_candidate("psmux.exe", managed_mux_cache=managed)
    assert due is not None
    assert restorer.has_demand is False

    # Governance defers on first attempt -> candidate is requeued, restoring demand!
    allow = [False]

    def fake_recheck(_gov: Any, _cp: str) -> None:
        if not allow[0]:
            raise _Deferred("backing off")

    monkeypatch.setattr(loop_governance, "recheck_status_monitor", fake_recheck)
    with pytest.raises(_Deferred):
        restore.run_due_restore_step(
            resume_restorer=restorer, due=due, governance=object(), deferred_exc=_Deferred,
        )
    assert restored == []
    assert restorer.has_demand is True

    # Governance becomes ready on next tick -> requeued candidate executes cleanly!
    allow[0] = True
    due2 = restorer.take_due_candidate("psmux.exe", managed_mux_cache=managed)
    assert due2 is not None and due2.snapshot.worktree_id == "gov-wt-1"
    out = restore.run_due_restore_step(
        resume_restorer=restorer, due=due2, governance=object(), deferred_exc=_Deferred,
    )
    assert out is not None and out["restored"] is True
    assert restored == [("gov-wt-1", 900 * 10_000_000)]
    assert restorer.has_demand is False


def test_restore_mux_all_cli_reflects_per_worktree_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse
    from agent_worktrees import output, reclaim_cli

    tracking_dir = tmp_path / "tracking-all"
    tracking_dir.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_kw: tracking_dir)
    rec1 = _make_record(tmp_path, worktree_id="all-ok-1")
    rec2 = _make_record(tmp_path, worktree_id="all-fail-2")
    tracking.save_record(rec1, tracking_dir / f"{rec1.worktree_id}.yaml")
    tracking.save_record(rec2, tracking_dir / f"{rec2.worktree_id}.yaml")

    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(output, "_json_output", captured.append)
    outcomes: dict[str, dict[str, Any]] = {
        "all-ok-1": {"ok": True, "restored": True, "eligible": True, "reason": "restored", "worktree_id": "all-ok-1"},
        "all-fail-2": {"ok": False, "restored": False, "eligible": True, "reason": "launch_uncertain:timeout", "worktree_id": "all-fail-2"},
    }
    monkeypatch.setattr(restore, "restore_worktree_mux", lambda wid, **_kw: outcomes[wid])
    args = argparse.Namespace(worktree_id=None, all=True, dry_run=False, resume_epoch=123, json=True)
    rc_fail = reclaim_cli.cmd_restore_mux(args)
    assert rc_fail == 1
    assert captured[-1]["ok"] is False

    outcomes["all-fail-2"] = {
        "ok": False, "restored": False, "eligible": False, "reason": "mux_already_live", "worktree_id": "all-fail-2",
    }
    rc_ok = reclaim_cli.cmd_restore_mux(args)
    assert rc_ok == 0
    assert captured[-1]["ok"] is True


@pytest.mark.skipif(sys.platform != "win32", reason="session-options.ps1 runs on Windows")
def test_session_options_ps1_sets_pane_scoped_remain_on_exit_failed(
    tmp_path: Path,
) -> None:
    import shutil

    pwsh = shutil.which("pwsh.exe") or shutil.which("pwsh")
    if not pwsh:
        pytest.skip("pwsh required")
    script = Path(__file__).resolve().parents[3] / "worktree-manager" / "bin" / "session-options.ps1"
    log_file = tmp_path / "psmux-calls.log"
    fake_mux = tmp_path / "fake-psmux.cmd"
    fake_mux.write_text(
        f'@echo off\r\necho %*>>"{log_file}"\r\nexit /b 0\r\n',
        encoding="utf-8",
    )
    runner = tmp_path / "run.ps1"
    runner.write_text(
        f"$script:AwPsmuxBin = '{fake_mux}'\n"
        f". '{script}'\n"
        "Set-AwPsmuxSessionOptions 'wt-ordinary-launch'\n",
        encoding="utf-8",
    )
    res = subprocess.run(
        [pwsh, "-NoProfile", "-NoLogo", "-File", str(runner)],
        cwd=tmp_path, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
    )
    assert res.returncode == 0, res.stderr
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert any("set-option -p -t wt-ordinary-launch remain-on-exit failed" in line for line in lines)


def test_restore_releases_real_launch_fence_before_confirming_native_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from agent_worktrees import agent_policy, launch_admission

    tracking_dir = tmp_path / "tracking-real-fence"
    tracking_dir.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_kw: tracking_dir)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_kw: object())
    monkeypatch.setattr(agent_policy, "require_record", lambda _p: None)
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    wt_root = tmp_path / "worktrees"
    wt_root.mkdir(exist_ok=True)
    monkeypatch.setattr(
        tracking, "_repo_for_record",
        lambda _c, _r: SimpleNamespace(anchor=str(anchor), worktree_root=str(wt_root)),
    )

    rec = _make_record(tmp_path, worktree_id="fence-wt-1")
    yaml_path = tracking_dir / f"{rec.worktree_id}.yaml"
    tracking.save_record(rec, yaml_path)

    # Confirm child's launch_admission.guard() succeeds BOTH while launcher() is
    # starting the pane AND during confirm_native_start (proving parent launch_fence
    # keeps lifecycle exclusion without holding the child's admission lease).
    admitted_during_launch = [False]
    admitted_during_confirm = [False]

    def launcher_runs_child_guard(_c: Any, r: tracking.WorktreeRecord, _h: str) -> dict[str, Any]:
        with launch_admission.guard(yaml_path):
            admitted_during_launch[0] = True
        return {"ok": True, "created": True, "session": f"wt-{r.worktree_id}"}

    def child_confirm(_mux: str, _head: str) -> tuple[bool, str]:
        with launch_admission.guard(yaml_path):
            admitted_during_confirm[0] = True
        return True, "restored"

    res = restore.restore_worktree_mux(
        rec.worktree_id,
        resume_epoch=55555,
        receipts=restore.RestoreReceiptStore(tmp_path / "receipts"),
        observe_mux=lambda _s: Observation("absent"),
        check_liveness=lambda _sid: "dead",
        has_conversation=lambda _sid: True,
        find_bound_copilots=lambda _w, _p: [],
        find_bridge_worktrees=lambda: set(),
        launcher=launcher_runs_child_guard,
        confirm_native_start=child_confirm,
    )
    assert res["ok"] is True and res["restored"] is True
    assert admitted_during_launch[0] is True
    assert admitted_during_confirm[0] is True

    # Verify _confirm_native_head_started requires hosting in a live pane of the target mux:
    # 1) Live head bound to live pane %1 in wt-fence-wt-1 -> confirmed restored.
    ok_hosted, reason_hosted = restore._confirm_native_head_started(
        "wt-fence-wt-1",
        HEAD_UUID,
        observe_mux=lambda _s: Observation("present", panes=(Pane("%1", False, True, ""),)),
        check_liveness=lambda _sid: "live",
        check_mux_binding=lambda _sid, _mux: {"session_name": "wt-fence-wt-1", "pane_id": "%1"},
        timeout_s=0.05,
        poll_s=0.01,
    )
    assert ok_hosted is True and reason_hosted == "restored"

    # 2) Live head owned by a bare/concurrent resume (no target-pane binding) -> refused.
    ok_bare, reason_bare = restore._confirm_native_head_started(
        "wt-fence-wt-1",
        HEAD_UUID,
        observe_mux=lambda _s: Observation("present", panes=(Pane("%1", False, True, ""),)),
        check_liveness=lambda _sid: "live",
        check_mux_binding=lambda _sid, _mux: None,
        timeout_s=0.03,
        poll_s=0.01,
    )
    assert ok_bare is False and reason_bare == "native_head_not_hosted_in_target_pane"

    # 3) Live head when target mux disappeared -> refused immediately as pane_exited_before_native_start.
    ok_gone, reason_gone = restore._confirm_native_head_started(
        "wt-fence-wt-1",
        HEAD_UUID,
        observe_mux=lambda _s: Observation("absent"),
        check_liveness=lambda _sid: "live",
        check_mux_binding=lambda _sid, _mux: {"session_name": "wt-fence-wt-1", "pane_id": "%1"},
        timeout_s=0.05,
        poll_s=0.01,
    )
    assert ok_gone is False and reason_gone == "pane_exited_before_native_start"

    # Verify record_explicit_stop and clear_explicit_stop_if_before serialize via per-key lock.
    import threading
    import time as _time
    from agent_worktrees import psmux_restore_store

    psmux_restore_store.record_explicit_stop("lock-wt-1", project="demo")
    marker = psmux_restore_store._stop_marker_path("demo", "lock-wt-1")
    before = _time.time() + 1.0
    in_lock = threading.Event()
    release_lock = threading.Event()
    writer_done = threading.Event()

    def concurrent_writer() -> None:
        in_lock.wait(timeout=5.0)
        psmux_restore_store.record_explicit_stop("lock-wt-1", project="demo")
        writer_done.set()

    worker = threading.Thread(target=concurrent_writer, daemon=True)
    worker.start()
    try:
        with tracking._RecordLock(marker, require_sidecar=True):
            in_lock.set()
            _time.sleep(0.15)
            # Concurrent writer MUST wait while our lock is held!
            assert not writer_done.is_set()
        worker.join(timeout=5.0)
        assert writer_done.is_set()
        # Newer marker written after `before - 2.0` is NOT cleared by an earlier cutoff.
        assert psmux_restore_store.clear_explicit_stop_if_before(
            "lock-wt-1", before_ts=before - 2.0, project="demo",
        ) is False
        assert psmux_restore_store.has_explicit_stop("lock-wt-1", project="demo") is True
    finally:
        release_lock.set()
        psmux_restore_store.clear_explicit_stop("lock-wt-1", project="demo")


def test_long_hibernation_excludes_sleep_time_and_reconciled_manual_restore_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from agent_worktrees import agent_policy

    tracking_dir = tmp_path / "tracking-25h"
    tracking_dir.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_kw: tracking_dir)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_kw: object())
    monkeypatch.setattr(agent_policy, "require_record", lambda _p: None)
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    wt_root = tmp_path / "worktrees"
    wt_root.mkdir(exist_ok=True)
    monkeypatch.setattr(
        tracking, "_repo_for_record",
        lambda _c, _r: SimpleNamespace(anchor=str(anchor), worktree_root=str(wt_root)),
    )
    monkeypatch.delenv("AGENT_WORKTREES_PSMUX_RESTORE", raising=False)

    rec = _make_record(tmp_path, worktree_id="long-hib-1", mux_live=True)
    yaml_path = tracking_dir / f"{rec.worktree_id}.yaml"
    tracking.save_record(rec, yaml_path)

    now = [1000.0]
    bias = [0]
    restorer = restore.ResidentPsmuxResumeRestorer(
        sleep_bias_reader=lambda: bias[0],
        clock=lambda: now[0],
        settle_delay_s=5.0,
        receipts=restore.RestoreReceiptStore(tmp_path / "receipts"),
    )
    managed = {
        "k1": {
            "project": "demo", "worktree_id": "long-hib-1",
            "mux_session": "wt-long-hib-1", "session_incarnation": "$1:100", "live": True,
        }
    }
    try:
        assert restorer.take_due_candidate("psmux.exe", managed_mux_cache=managed) is None
        restorer.observe_live_mux({"wt-long-hib-1"}, managed_mux_cache=managed)

        # Finding 1 (Pass 14): 25-hour hibernation advances BOTH monotonic clock and SleepTimeBias.
        hibernation_s = 25 * 3600
        now[0] += hibernation_s + 2.0
        bias[0] += hibernation_s * 10_000_000
        assert restorer.take_due_candidate("psmux.exe", managed_mux_cache={}) is None
        assert restorer.has_demand is True
        now[0] += 6.0
        due = restorer.take_due_candidate("psmux.exe", managed_mux_cache={})
        assert due is not None and due.snapshot.worktree_id == "long-hib-1"

        # Finding 2 (Pass 14): after ResidentSessionReconciler stamps observed absence mux_live=False
        # (with NO explicit Stop marker), manual restore_worktree_mux(..., snapshot=None) loads the
        # durable last-live snapshot and succeeds.
        rec.mux_live = False
        tracking.save_record(rec, yaml_path)
        manual_res = restore.restore_worktree_mux(
            rec.worktree_id,
            resume_epoch=bias[0],
            project="demo",
            snapshot=None,
            receipts=restore.RestoreReceiptStore(tmp_path / "receipts"),
            observe_mux=lambda _s: Observation("absent"),
            check_liveness=lambda _sid: "dead",
            has_conversation=lambda _sid: True,
            find_bound_copilots=lambda _w, _p: [],
            find_bridge_worktrees=lambda: set(),
            launcher=lambda _c, r, _h: {"ok": True, "created": True, "session": f"wt-{r.worktree_id}"},
            confirm_native_start=lambda _m, _h: (True, "restored"),
        )
        assert manual_res["ok"] is True and manual_res["restored"] is True

        # Explicit Stop clears durable last-live and still refuses manual restore.
        restore.record_explicit_stop(rec.worktree_id, project="demo")
        stopped_res = restore.restore_worktree_mux(
            rec.worktree_id,
            resume_epoch=bias[0] + 1,
            project="demo",
            snapshot=None,
            receipts=restore.RestoreReceiptStore(tmp_path / "receipts"),
            observe_mux=lambda _s: Observation("absent"),
            check_liveness=lambda _sid: "dead",
            has_conversation=lambda _sid: True,
            find_bound_copilots=lambda _w, _p: [],
            find_bridge_worktrees=lambda: set(),
            launcher=lambda _c, r, _h: {"ok": True, "created": True, "session": f"wt-{r.worktree_id}"},
            confirm_native_start=lambda _m, _h: (True, "restored"),
        )
        assert stopped_res["ok"] is False and stopped_res["reason"] == "explicitly_stopped_mux"
    finally:
        restore.clear_explicit_stop(rec.worktree_id, project="demo")
        restore.clear_last_live(rec.worktree_id, project="demo")


def test_pass15_profile_replay_probe_failure_stop_strict_exec_leg_and_timestamp_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from agent_worktrees import (
        agent_policy,
        handoff_cli,
        launch_seed_exec,
        profile_assignment,
        retained_native_resume,
        session_driver,
        session_liveness,
        session_model_state,
    )

    tracking_dir = tmp_path / "tracking-p15"
    tracking_dir.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_kw: tracking_dir)
    monkeypatch.delenv("AGENT_WORKTREES_PSMUX_RESTORE", raising=False)

    rec = _make_record(tmp_path, worktree_id="p15-wt-1", mux_live=True)
    yaml_path = tracking_dir / f"{rec.worktree_id}.yaml"
    tracking.save_record(rec, yaml_path)

    # 1) Assigned-profile replay: _launch_same_head_restore replays existing assignment
    # without allocating a new one and passes profile to _build_launch_cmd + _build_env + _apply_assignment_env.
    fake_profile = SimpleNamespace(name="fast-profile")
    fake_selection = profile_assignment.LaunchProfileSelection(profile=fake_profile)  # type: ignore[arg-type]
    seen_build_profile: list[Any] = []
    seen_env_profile: list[Any] = []
    seen_assign_env: list[Any] = []

    monkeypatch.setattr(profile_assignment, "assignment_for_session", lambda _r, _sid: object())
    monkeypatch.setattr(profile_assignment, "replay", lambda *_a, **_kw: fake_selection)
    monkeypatch.setattr(handoff_cli, "_preflight_launch", lambda *_a, **_kw: SimpleNamespace(error=None))
    monkeypatch.setattr(session_model_state, "record_selection", lambda *_a, **_kw: None)
    def fake_build_cmd(_c: Any, _a: Any, _wd: str, *, profile: Any = None, **_kw: Any) -> list[str]:
        seen_build_profile.append(profile)
        return ["copilot"]

    def fake_build_env(profile: Any, _re: Any, **_kw: Any) -> dict[str, str]:
        seen_env_profile.append(profile)
        return {"PROFILE": "1"}

    def fake_apply_env(env: dict[str, str], sel: Any) -> dict[str, str]:
        seen_assign_env.append(sel)
        return env

    monkeypatch.setattr(handoff_cli, "_build_launch_cmd", fake_build_cmd)
    monkeypatch.setattr(handoff_cli, "_repo_session_env", lambda *_a, **_kw: {})
    monkeypatch.setattr(handoff_cli, "_build_env", fake_build_env)
    monkeypatch.setattr(handoff_cli, "_apply_assignment_env", fake_apply_env)
    monkeypatch.setattr(session_driver, "apply_saved", lambda *_a, **_kw: None)
    monkeypatch.setattr(launch_seed_exec, "deferred_command", lambda cmd, _p, **_kw: cmd)
    monkeypatch.setattr(sessions, "mux_new_session", lambda *_a, **_kw: {"ok": True, "created": True})

    res_prof = restore._launch_same_head_restore(SimpleNamespace(copilot_profiles=[]), rec, HEAD_UUID)  # type: ignore[arg-type]
    assert res_prof["ok"] is True
    assert seen_build_profile == [fake_profile]
    assert seen_env_profile == [fake_profile]
    assert seen_assign_env == [fake_selection]

    # 2) Execution-leg recheck at final admission: valid provider leg set during setup refuses automatic restore.
    monkeypatch.setattr(agent_policy, "require", lambda _p: None)
    monkeypatch.setattr(retained_native_resume, "require_record", lambda _r, _s: None)
    monkeypatch.setattr(session_liveness, "session_liveness", lambda _s: "dead")
    monkeypatch.setattr(sessions, "has_mux_session", lambda _wt: True)
    monkeypatch.setattr(sessions, "mux_active_pane", lambda _wt: "%1")
    monkeypatch.setattr(
        sessions, "verify_worktree_active",
        lambda _r: SimpleNamespace(probes_ok=True, mux_probe_ok=True, live_session_ids=[], bare=False, mux_live=True),
    )
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setenv("PSMUX_SESSION", "wt-p15-wt-1")
    monkeypatch.setattr(tracking, "derive_execution_leg", lambda _r: SimpleNamespace(leg="provider"))
    refused_leg = launch_seed_exec._prepare(
        yaml_path, ["copilot", "--resume", HEAD_UUID],
        invoke=False, seed_id=None, admission_only=True,
        native_resume_session=HEAD_UUID, automatic_restore=True,
    )
    assert isinstance(refused_leg, int) and refused_leg != 0
    monkeypatch.setattr(tracking, "derive_execution_leg", lambda _r: None)

    # 3) Timestamp-only YAML refresh skips durable save_last_live; 4) Temporary post-resume probe failure
    # preserves durable last-live across subsequent absent catalog sweeps.
    saved_snapshots: list[dict[str, Any]] = []
    real_save = restore.save_last_live

    def spy_save(data: dict[str, Any]) -> None:
        saved_snapshots.append(data)
        real_save(data)

    monkeypatch.setattr(restore, "save_last_live", spy_save)
    now = [100.0]
    bias = [0]
    restorer = restore.ResidentPsmuxResumeRestorer(
        sleep_bias_reader=lambda: bias[0],
        clock=lambda: now[0],
        settle_delay_s=5.0,
        receipts=restore.RestoreReceiptStore(tmp_path / "receipts"),
        restore_fn=lambda wid, **_kw: {"ok": False, "restored": False, "reason": "bridge_owner_unverified", "worktree_id": wid},
    )
    managed = {
        "k1": {
            "project": "demo", "worktree_id": "p15-wt-1",
            "mux_session": "wt-p15-wt-1", "session_incarnation": "$1:100", "live": True,
        }
    }
    try:
        assert restorer.take_due_candidate("psmux.exe", managed_mux_cache=managed) is None
        restorer.observe_live_mux({"wt-p15-wt-1"}, managed_mux_cache=managed)
        assert len(saved_snapshots) == 1

        # Rewrite tracking YAML with only a refreshed mux_live_at timestamp (identical recovery identity).
        rec.mux_live_at = "2026-12-26T00:30:00Z"
        tracking.save_record(rec, yaml_path)
        now[0] = 120.0
        restorer.observe_live_mux({"wt-p15-wt-1"}, managed_mux_cache=managed)
        # Zero additional durable fsync writes on timestamp-only YAML refresh!
        assert len(saved_snapshots) == 1

        # Resume -> temporary bridge_owner_unverified failure -> next absent sweep MUST preserve last-live.
        now[0] = 200.0
        bias[0] = 600 * 10_000_000
        assert restorer.take_due_candidate("psmux.exe", managed_mux_cache={}) is None
        now[0] = 210.0
        due = restorer.take_due_candidate("psmux.exe", managed_mux_cache={})
        assert due is not None
        out = restorer.execute_candidate(due)
        assert out is not None and out["reason"] == "bridge_owner_unverified"
        now[0] = 240.0
        restorer.observe_live_mux(set(), managed_mux_cache={})
        assert restore.load_last_live("p15-wt-1", project="demo") is not None

        # 5) Stop persistence failure aborts restart_worktree_copilot BEFORE stopping the owner.
        from agent_worktrees import psmux_restore_store

        kill_called = [False]
        monkeypatch.setattr(sessions, "has_mux_session", lambda _wt: True)
        monkeypatch.setattr(sessions, "mux_session_env_var", lambda *_a, **_kw: None)
        monkeypatch.setattr(session_driver, "prepare_restart_driver", lambda *_a, **_kw: ({}, None))
        monkeypatch.setattr(
            psmux_restore_store, "persist_explicit_stop_for_worktree",
            lambda _wt: (_ for _ in ()).throw(OSError("disk full")),
        )
        monkeypatch.setattr(sessions, "kill_tmux_session", lambda _wt: kill_called.__setitem__(0, True) or True)
        stop_fail = sessions.restart_worktree_copilot("p15-wt-1", graceful=False)
        assert stop_fail["ok"] is False and "Stop intent" in str(stop_fail.get("error"))
        assert kill_called[0] is False

        # Pass 16: missing mux branch ALSO fails closed if Stop persistence fails.
        monkeypatch.setattr(sessions, "has_mux_session", lambda _wt: False)
        stop_missing_fail = sessions.restart_worktree_copilot("p15-wt-1", graceful=False)
        assert stop_missing_fail["ok"] is False and "Stop intent" in str(stop_missing_fail.get("error"))

        # Pass 16: unavailable SleepTimeBias (None) on post-resume absent sweep preserves snapshots.
        bias_opt: list[int | None] = [0]
        now2 = [100.0]
        restorer2 = restore.ResidentPsmuxResumeRestorer(
            sleep_bias_reader=lambda: bias_opt[0],
            clock=lambda: now2[0],
            settle_delay_s=5.0,
            receipts=restore.RestoreReceiptStore(tmp_path / "receipts2"),
        )
        assert restorer2.take_due_candidate("psmux.exe", managed_mux_cache=managed) is None
        restorer2.observe_live_mux({"wt-p15-wt-1"}, managed_mux_cache=managed)
        assert "p15-wt-1" in restorer2._tracked_live
        bias_opt[0] = None
        now2[0] = 200.0
        restorer2.observe_live_mux(set(), managed_mux_cache={})
        assert "p15-wt-1" in restorer2._tracked_live
        assert restore.load_last_live("p15-wt-1", project="demo") is not None
        # Once SleepTimeBias recovers with post-resume jump, session is still queued.
        bias_opt[0] = 1200 * 10_000_000
        assert restorer2.take_due_candidate("psmux.exe", managed_mux_cache={}) is None
        now2[0] = 210.0
        due_after_none = restorer2.take_due_candidate("psmux.exe", managed_mux_cache={})
        assert due_after_none is not None and due_after_none.snapshot.worktree_id == "p15-wt-1"
        # Pass 17: unreadable/denied unregistered foreign-session owner fails closed as process_owner_unverified.
        from agent_worktrees import reclaim

        foreign_state_dir = tmp_path / "foreign-session-state"
        foreign_sess = foreign_state_dir / "88888888-7777-4666-8555-444444444444"
        foreign_sess.mkdir(parents=True)
        (foreign_sess / "inuse.9191.lock").write_text("9191", encoding="utf-8")
        (foreign_sess / "workspace.yaml").write_text(f"cwd: {rec.worktree_path}\n", encoding="utf-8")
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: foreign_state_dir)
        monkeypatch.setattr(reclaim, "build_process_table", lambda: {1: {"ppid": 0, "name": "system"}})
        monkeypatch.setattr(reclaim, "resolve_bound_copilots", lambda **_kw: [])
        monkeypatch.setattr(session_liveness, "lock_pid_state", lambda _pid, **_kw: None)
        denied_res = restore.evaluate_worktree_for_restore(
            rec,
            observe_mux=lambda _s: Observation("absent"),
            check_liveness=lambda _sid: "dead",
            has_conversation=lambda _sid: True,
            find_bridge_worktrees=lambda: set(),
        )
        assert denied_res["eligible"] is False
        assert denied_res["reason"] == "process_owner_unverified"

        # Pass 17: Stop serializes with restoration FinalizeLock so mux created during lock
        # wait is observed as had_session=True (never returning ok=True while leaving owner running).
        from agent_worktrees import finalize
        import threading as _threading
        import time as _time2

        wt_root17 = tmp_path / "wt-root-17"
        wt_root17.mkdir(exist_ok=True)
        monkeypatch.setattr(cfg, "load_config", lambda *_a, **_kw: object())
        monkeypatch.setattr(tracking, "_owning_tracking_dir", lambda _wid, repo=None: tracking_dir)
        monkeypatch.setattr(
            tracking, "_repo_for_record",
            lambda _c, _r: SimpleNamespace(worktree_root=str(wt_root17)),
        )
        monkeypatch.setattr(
            psmux_restore_store, "persist_explicit_stop_for_worktree",
            lambda _wid: restore.record_explicit_stop("p15-wt-1", project="demo", strict=True),
        )
        mux_present = [False]
        monkeypatch.setattr(sessions, "has_mux_session", lambda _wt: mux_present[0])
        stop_result: list[bool] = []
        stop_started = _threading.Event()

        def run_stop_check() -> None:
            stop_started.set()
            stop_result.append(psmux_restore_store.persist_stop_and_check_mux("p15-wt-1"))

        t_stop = _threading.Thread(target=run_stop_check, daemon=True)
        with finalize.FinalizeLock(wt_root17 / ".finalize.lock", timeout=10, stale_after=3600):
            t_stop.start()
            stop_started.wait(timeout=2.0)
            _time2.sleep(0.1)
            # Restoration creates the mux BEFORE releasing FinalizeLock.
            mux_present[0] = True
        t_stop.join(timeout=5.0)
        assert stop_result == [True]
        assert restore.has_explicit_stop("p15-wt-1", project="demo") is True
    finally:
        restore.clear_explicit_stop("p15-wt-1", project="demo")
        restore.clear_last_live("p15-wt-1", project="demo")


def test_apply_psmux_sets_remain_on_exit_failed_best_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions, "_mux_bin", lambda mux=None: mux or "psmux.exe")
    monkeypatch.setattr(mux_session_options, "_psmux_passthrough_fragment", lambda: None)

    calls: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        # Simulate older psmux rejecting remain-on-exit failed while accepting others.
        rc = 1 if "remain-on-exit" in argv else 0
        return subprocess.CompletedProcess(argv, rc, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert mux_session_options.apply_mux_session_options("wt-win-remain", mux="psmux.exe") is True
    assert ["psmux.exe", "set-option", "-p", "-t", "wt-win-remain", "remain-on-exit", "failed"] in calls
