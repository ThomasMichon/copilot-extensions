"""Strictly-typed Windows regressions for PSMux hibernate-resume restoration."""

from __future__ import annotations

from contextlib import nullcontext
import subprocess
from pathlib import Path
from typing import Any, Literal

import pytest
from agent_remote_driver.mux_observation_types import Observation, Pane

from agent_worktrees import (
    bridge_acquisition_launch,
    config as cfg,
    mux_session_options,
    psmux_hibernate_restore as restore,
    sessions,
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
        rec, **{**kwargs, "observe_mux": lambda _s: Observation("present", panes=(Pane("%1", False, True, ""),))},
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
        _make_record(tmp_path, mux_live=False), **kwargs,
    )["reason"] == "no_prior_live_mux_proof"
    assert restore.evaluate_worktree_for_restore(
        _make_record(tmp_path, has_pending_handoff=True), **kwargs,
    )["reason"] == "pending_handoff"
    assert restore.evaluate_worktree_for_restore(
        _make_record(tmp_path, pending_seed="pending"), **kwargs,
    )["reason"] == "pending_seed"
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
    monkeypatch.setattr(cfg, "load_config", lambda: object())
    monkeypatch.setattr(tracking, "_repo_for_record", lambda _c, _r: object())
    monkeypatch.setattr(
        bridge_acquisition_launch, "launch_fence", lambda _repo, _p: nullcontext(),
    )

    rec = _make_record(tmp_path, worktree_id="idem-wt-1234")
    tracking.save_record(rec, tracking_dir / f"{rec.worktree_id}.yaml")

    store = restore.RestoreReceiptStore(tmp_path / "receipts.json")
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


def test_resident_psmux_resume_restorer_waits_for_settle_after_sleep_bias_jump(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracking_dir = tmp_path / "tracking"
    tracking_dir.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_kw: tracking_dir)
    rec = _make_record(tmp_path, worktree_id="wake-wt-5678")
    tracking.save_record(rec, tracking_dir / f"{rec.worktree_id}.yaml")
    monkeypatch.delenv("AGENT_WORKTREES_PSMUX_RESTORE", raising=False)

    now = [100.0]
    sleep_bias = [0]
    restored_calls: list[tuple[str, int]] = []

    def fake_restore(
        worktree_id: str, *, resume_epoch: int, **_kwargs: Any,
    ) -> dict[str, Any]:
        restored_calls.append((worktree_id, resume_epoch))
        return {"ok": True, "restored": True, "worktree_id": worktree_id}

    restorer = restore.ResidentPsmuxResumeRestorer(
        activate_project=lambda _path, force=True: None,
        sleep_bias_reader=lambda: sleep_bias[0],
        clock=lambda: now[0],
        settle_delay_s=10.0,
        receipts=restore.RestoreReceiptStore(tmp_path / "receipts.json"),
        restore_fn=fake_restore,
    )

    # Pre-resume: observe live session and baseline SleepTimeBias = 0.
    restorer.observe("wt-wake-wt-5678", rec.worktree_path)
    assert restorer.step("psmux.exe") is None
    assert restored_calls == []

    # Hibernate-resume occurs: SleepTimeBias jumps by 30 minutes (1800s in 100ns ticks).
    now[0] = 200.0
    sleep_bias[0] = 1800 * 10_000_000
    # Immediately after wake (t=200s < settle 210s): must wait past the ~6s exit window.
    assert restorer.step("psmux.exe") is None
    assert restored_calls == []

    now[0] = 206.0
    assert restorer.step("psmux.exe") is None
    assert restored_calls == []

    # Past settle window (t=210.5s): restores once for the observed pre-resume session.
    now[0] = 210.5
    outcome = restorer.step("psmux.exe")
    assert outcome is not None and outcome["restored"] is True
    assert restored_calls == [("wake-wt-5678", 1800 * 10_000_000)]

    # Subsequent steady-state ticks with unchanged SleepTimeBias do zero work.
    now[0] = 240.0
    assert restorer.step("psmux.exe") is None
    assert len(restored_calls) == 1

    # Killswitch disables automatic restoration cleanly.
    monkeypatch.setenv("AGENT_WORKTREES_PSMUX_RESTORE", "0")
    now[0] = 300.0
    sleep_bias[0] = 3600 * 10_000_000
    assert restorer.step("psmux.exe") is None
    assert len(restored_calls) == 1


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
