"""Focused tests for O(1) fast launch/resume guards, leases, local custody, and sanitized refusals."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import threading
import time
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from agent_worktrees import fast_launch_guard as guard
from agent_worktrees import launch_execution, launch_seed_state, reclaim, reclaim_binding
from agent_worktrees import session_liveness, sessions, tracking


def _fake_record(
    tmp_path: Path,
    *,
    worktree_id: str = "wt-fast",
    status: str = "active",
    head: str | None = None,
    session_ids: tuple[str, ...] = (),
    pending_handoffs: list[dict[str, Any]] | None = None,
    opaque_leg: bool = False,
) -> Any:
    return SimpleNamespace(
        worktree_id=worktree_id,
        worktree_path=str(tmp_path / worktree_id),
        status=status,
        resolved_head_session=head,
        sessions=[SimpleNamespace(session_id=sid) for sid in session_ids],
        pending_handoffs=pending_handoffs or [],
        execution_leg_opaque=opaque_leg,
        session_backend_opaque=False,
    )


def test_probe_session_liveness_o1_distinguishes_absent_stale_live_and_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path)

    # Newly allocated SID: absent allowed -> "absent"; retained SID -> "unknown" (fail closed)
    assert guard.probe_session_liveness_o1("new-sid", allow_absent=True) == "absent"
    assert guard.probe_session_liveness_o1("retained-sid", allow_absent=False) == "unknown"

    # Stale dead-PID lock -> "dead"
    stale_dir = tmp_path / "stale-sid"
    stale_dir.mkdir()
    (stale_dir / "inuse.999991.lock").write_text("", encoding="utf-8")
    monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: False)
    assert guard.probe_session_liveness_o1("stale-sid", allow_absent=False) == "dead"

    # Live Copilot PID -> "live"
    monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: True)
    assert guard.probe_session_liveness_o1("stale-sid", allow_absent=False) == "live"

    # Unreadable/unknown PID state -> "unknown"
    monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: None)
    assert guard.probe_session_liveness_o1("stale-sid", allow_absent=False) == "unknown"

    # Malformed lock name -> "unknown"
    bad_dir = tmp_path / "bad-sid"
    bad_dir.mkdir()
    (bad_dir / "inuse.notapid.lock").write_text("", encoding="utf-8")
    assert guard.probe_session_liveness_o1("bad-sid", allow_absent=False) == "unknown"


def test_check_fast_cold_admission_refuses_conflicts_and_uncertain_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path)
    monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda _pid: False)
    monkeypatch.setattr(guard, "probe_single_mux_session_o1", lambda *_a, **_kw: ("absent", None))

    head_sid = str(uuid4())
    (tmp_path / head_sid).mkdir()

    # Clean exact-head resume succeeds
    rec = _fake_record(tmp_path, head=head_sid, session_ids=(head_sid,))
    guard.check_fast_cold_admission(rec, native_resume_session=head_sid)

    # Retained-head mismatch refuses
    with pytest.raises(guard.FastLaunchRefusal) as exc_info:
        guard.check_fast_cold_admission(rec, native_resume_session="other-head")
    assert exc_info.value.code == "retained-head-mismatch"

    # Missing retained session dir refuses
    missing_sid = str(uuid4())
    rec_missing = _fake_record(tmp_path, head=missing_sid, session_ids=(missing_sid,))
    with pytest.raises(guard.FastLaunchRefusal) as exc_info:
        guard.check_fast_cold_admission(rec_missing, native_resume_session=missing_sid)
    assert exc_info.value.code == "session-liveness-unknown"

    # Terminal transition refuses, while planned resumable finalized status is allowed
    rec_final = _fake_record(tmp_path, status="finalized", head=head_sid, session_ids=(head_sid,))
    with pytest.raises(guard.FastLaunchRefusal) as exc_info:
        guard.check_fast_cold_admission(rec_final, planned_status="active")
    assert exc_info.value.code == "worktree-status-terminal"
    guard.check_fast_cold_admission(rec_final, planned_status="finalized", native_resume_session=head_sid)

    # Pending handoff refuses
    rec_handoff = _fake_record(tmp_path, pending_handoffs=[{"id": "h1"}])
    with pytest.raises(guard.FastLaunchRefusal) as exc_info:
        guard.check_fast_cold_admission(rec_handoff)
    assert exc_info.value.code == "pending-handoff-active"

    # Exceeded probe budget fails closed
    many_sids = tuple(f"sid-{i}" for i in range(guard.MAX_SESSION_PROBES + 1))
    rec_many = _fake_record(tmp_path, session_ids=many_sids)
    with pytest.raises(guard.FastLaunchRefusal) as exc_info:
        guard.check_fast_cold_admission(rec_many)
    assert exc_info.value.code == "session-probe-budget-exceeded"

    # Conflicting live mux refuses unless own_pane matches active pane
    monkeypatch.setattr(guard, "probe_single_mux_session_o1", lambda *_a, **_kw: ("present", "%7"))
    with pytest.raises(guard.FastLaunchRefusal) as exc_info:
        guard.check_fast_cold_admission(rec, own_pane="%9")
    assert exc_info.value.code == "mux-session-already-live"
    guard.check_fast_cold_admission(rec, own_pane="%7")

    # Unknown mux probe fails closed
    monkeypatch.setattr(guard, "probe_single_mux_session_o1", lambda *_a, **_kw: ("unknown", None))
    with pytest.raises(guard.FastLaunchRefusal) as exc_info:
        guard.check_fast_cold_admission(rec)
    assert exc_info.value.code == "mux-probe-unavailable"


def test_launch_fences_serialize_competing_session_and_worktree_launches(tmp_path: Path) -> None:
    record_path = tmp_path / "wt-race.yaml"
    record_path.write_text("worktree_id: wt-race\n", encoding="utf-8")
    sid = str(uuid4())

    entered = threading.Event()
    release = threading.Event()
    competitor_error: list[str] = []

    def holder() -> None:
        with guard.launch_fences(record_path, sid, timeout=2.0):
            entered.set()
            release.wait(timeout=5.0)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert entered.wait(timeout=2.0)
    try:
        with pytest.raises(guard.FastLaunchRefusal) as exc_info:
            with guard.launch_fences(record_path, sid, timeout=0.0):
                pass
        assert exc_info.value.code == "launch-fence-busy"

        # A different worktree targeting the SAME session_id is also blocked by the session lease
        other_record = tmp_path / "wt-other.yaml"
        other_record.write_text("worktree_id: wt-other\n", encoding="utf-8")
        with pytest.raises(guard.FastLaunchRefusal) as exc_info:
            with guard.launch_fences(other_record, sid, timeout=0.0):
                pass
        assert exc_info.value.code == "launch-fence-busy"
    finally:
        release.set()
        thread.join(timeout=2.0)


def test_wait_for_native_ownership_rejects_receipt_only_and_accepts_live_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path)
    sid = str(uuid4())
    state_file = tmp_path / "headed.json"

    # native_starting alone must NEVER certify ownership
    state_file.write_text(json.dumps({"state": "native_starting", "child_pid": os.getpid()}), encoding="utf-8")
    monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda _pid: True)
    owned, _ = guard.wait_for_native_ownership(
        sid, coordinator_pid=os.getpid(), state_file=state_file, timeout=0.06,
    )
    assert owned is False

    # running + live Copilot PID certifies ownership
    state_file.write_text(json.dumps({"state": "running", "child_pid": os.getpid()}), encoding="utf-8")
    owned, child_pid = guard.wait_for_native_ownership(
        sid, coordinator_pid=os.getpid(), state_file=state_file, timeout=0.5,
    )
    assert owned is True
    assert child_pid == os.getpid()


def test_resolve_bound_copilots_skips_process_table_scan_on_cold_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path)
    sid = str(uuid4())
    (tmp_path / sid).mkdir()
    monkeypatch.setattr(
        reclaim, "build_process_table",
        lambda: pytest.fail("cold worktree must not scan the host process table"),
    )
    assert reclaim_binding.resolve_bound_copilots(
        worktree_id="wt-cold", worktree_path=str(tmp_path), session_ids=[sid], strict=True,
    ) == []


def test_record_async_notifier_failure_writes_observable_jsonl(tmp_path: Path) -> None:
    guard.record_async_notifier_failure(
        tmp_path, phase="spawned", worktree_id="wt-obs", error="daemon\nunreachable",
    )
    log_path = tmp_path / "launch-notifier-errors.jsonl"
    assert log_path.is_file()
    entry = json.loads(log_path.read_text(encoding="utf-8").strip())
    assert entry["phase"] == "spawned"
    assert entry["worktree_id"] == "wt-obs"
    assert entry["error"] == "daemon unreachable"


@pytest.mark.skipif(
    os.name != "nt" or shutil.which("pwsh") is None, reason="Windows PowerShell required",
)
def test_windows_admission_refusal_reason_surfaces_timeout_and_scrubs_local_paths() -> None:
    from agent_procutil.owned_process import run_caller_owned

    script = Path(__file__).resolve().parents[1] / "scripts" / "native-seed-boundary.ps1"
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    cmd = (
        f". '{script}'; "
        "$r1 = Get-AwAdmissionRefusalReason '' $false @{ timed_out = $true }; "
        "$r2 = Get-AwAdmissionRefusalReason 'Startup admission refused: failed at C:\\Users\\alice\\secret\\wt.yaml' $false @{}; "
        "ConvertTo-Json -Compress -InputObject @{ timeout = $r1; scrubbed = $r2 }"
    )
    result = run_caller_owned(
        [pwsh, "-NoProfile", "-NoLogo", "-Command", cmd],
        timeout=15, max_stdout_bytes=4096, max_stderr_bytes=4096,
    )
    assert result.returncode == 0, result.stderr
    parsed = json.loads(result.stdout)
    assert "timed out" in parsed["timeout"].lower()
    assert "C:\\Users" not in parsed["scrubbed"]
    assert "<local-path>" in parsed["scrubbed"]
