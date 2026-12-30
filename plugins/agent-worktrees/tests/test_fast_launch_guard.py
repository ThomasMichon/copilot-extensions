"""Focused tests for O(1) fast launch/resume guards, leases, local custody, and sanitized refusals."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import threading
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from agent_worktrees import fast_launch_guard as guard
from agent_worktrees import launch_seed_native, launch_seed_state, reclaim, reclaim_binding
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
    for idx, bad_name in enumerate(("inuse.999991.extra.lock", "inuse.0.lock", "inuse.-5.lock", "inuse.007.lock")):
        malformed_sid = f"malformed-{idx}"
        malformed_dir = tmp_path / malformed_sid
        malformed_dir.mkdir()
        (malformed_dir / bad_name).write_text("", encoding="utf-8")
        monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda _pid: False)
        assert guard.probe_session_liveness_o1(malformed_sid, allow_absent=False) == "unknown"
        assert guard.probe_session_liveness_o1(malformed_sid, allow_absent=True) == "unknown"
        assert session_liveness.session_liveness(malformed_sid) == "unknown"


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
    # for ordinary worktrees but STILL refused for managed (system/bridge) worktrees.
    rec_final = _fake_record(tmp_path, status="finalized", head=head_sid, session_ids=(head_sid,))
    with pytest.raises(guard.FastLaunchRefusal) as exc_info:
        guard.check_fast_cold_admission(rec_final, planned_status="active")
    assert exc_info.value.code == "worktree-status-terminal"
    guard.check_fast_cold_admission(rec_final, planned_status="finalized", native_resume_session=head_sid)

    for managed_kind in ("system", "bridge"):
        rec_managed_final: Any = SimpleNamespace(
            worktree_id=f"wt-{managed_kind}-final",
            worktree_path=str(tmp_path / f"wt-{managed_kind}-final"),
            kind=managed_kind,
            status="finalized",
            resolved_head_session=head_sid,
            sessions=[SimpleNamespace(session_id=head_sid, state="active")],
            pending_handoffs=[],
            execution_leg_opaque=False,
            session_backend_opaque=False,
        )
        with pytest.raises(guard.FastLaunchRefusal) as exc_info:
            guard.check_fast_cold_admission(
                rec_managed_final, planned_status="finalized", native_resume_session=head_sid,
            )
        assert exc_info.value.code == "worktree-status-terminal"

    # Pending handoff refuses
    rec_handoff = _fake_record(tmp_path, pending_handoffs=[{"id": "h1"}])
    with pytest.raises(guard.FastLaunchRefusal) as exc_info:
        guard.check_fast_cold_admission(rec_handoff)
    assert exc_info.value.code == "pending-handoff-active"

    # Exceeded lock-bearing probe budget fails closed, while >16 dead historical sessions succeed,
    # AND an older concluded session that still holds a live lock is NEVER omitted!
    lock_sids = [f"locked-{i}" for i in range(guard.MAX_SESSION_PROBES + 1)]
    for lsid in lock_sids:
        ldir = tmp_path / lsid
        ldir.mkdir()
        (ldir / "inuse.888888.lock").write_text("", encoding="utf-8")
    many_locked: Any = SimpleNamespace(
        worktree_id="wt-many-locked",
        worktree_path=str(tmp_path / "wt-many-locked"),
        status="active",
        resolved_head_session=head_sid,
        sessions=[SimpleNamespace(session_id=lsid, state="active") for lsid in lock_sids],
        pending_handoffs=[],
        execution_leg_opaque=False,
        session_backend_opaque=False,
    )
    with pytest.raises(guard.FastLaunchRefusal) as exc_info:
        guard.check_fast_cold_admission(many_locked)
    assert exc_info.value.code == "session-probe-budget-exceeded"

    many_historical: Any = SimpleNamespace(
        worktree_id="wt-many-hist",
        worktree_path=str(tmp_path / "wt-many-hist"),
        status="active",
        resolved_head_session=head_sid,
        sessions=[
            *[SimpleNamespace(session_id=f"hist-{i}", state="concluded") for i in range(25)],
            SimpleNamespace(session_id=head_sid, state="active"),
        ],
        pending_handoffs=[],
        execution_leg_opaque=False,
        session_backend_opaque=False,
    )
    guard.check_fast_cold_admission(many_historical, native_resume_session=head_sid)

    # Even if hist-0 (the oldest of 25 concluded sessions) still holds a live Copilot lock, refuse!
    old_live_dir = tmp_path / "hist-0"
    old_live_dir.mkdir()
    (old_live_dir / "inuse.777777.lock").write_text("", encoding="utf-8")
    monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: pid == 777777)
    with pytest.raises(guard.FastLaunchRefusal) as exc_info:
        guard.check_fast_cold_admission(many_historical, native_resume_session=head_sid)
    assert exc_info.value.code == "live-session-holder"
    monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda _pid: False)

    # Conflicting live mux refuses unless own_pane AND caller mux session match
    monkeypatch.setattr(guard, "probe_single_mux_session_o1", lambda *_a, **_kw: ("present", "%7"))
    monkeypatch.setenv("PSMUX_SESSION", sessions.mux_session_name(rec.worktree_id))
    monkeypatch.delenv("PSMUX_TARGET_SESSION", raising=False)
    with pytest.raises(guard.FastLaunchRefusal) as exc_info:
        guard.check_fast_cold_admission(rec, own_pane="%9")
    assert exc_info.value.code == "mux-session-already-live"
    guard.check_fast_cold_admission(rec, own_pane="%7")

    # Foreign server with identical pane ID (%7) still refuses
    monkeypatch.setenv("PSMUX_SESSION", "wt-foreign-server")
    with pytest.raises(guard.FastLaunchRefusal) as exc_info:
        guard.check_fast_cold_admission(rec, own_pane="%7")
    assert exc_info.value.code == "mux-session-already-live"
    monkeypatch.setenv("PSMUX_SESSION", sessions.mux_session_name(rec.worktree_id))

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


def test_prepare_preadmitted_path_bypasses_heavy_verify_worktree_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_remote_driver.headed import launcher as headed_launcher
    from agent_remote_driver.session_host.osutil import process_start_time
    from agent_worktrees import agent_policy

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    tracking_dir = tmp_path / "worktrees"
    sid = str(uuid4())
    session_dir = tmp_path / "session-state" / sid
    session_dir.mkdir(parents=True)
    rec = tracking.create_new_record(
        "wt-prep", "worktree/wt-prep", str(checkout), "demo", "test", "windows", tracking_dir,
    )
    rec.sessions = [tracking.SessionEntry(session_id=sid, started_at="2026-12-29T00:00:00")]
    tracking.save_record(rec, rec.yaml_path)

    monkeypatch.chdir(checkout)
    monkeypatch.setattr(agent_policy, "require", lambda *_a, **_k: None)
    monkeypatch.setattr(agent_policy, "require_record", lambda *_a, **_k: None)
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path / "session-state")
    monkeypatch.setattr(
        sessions, "verify_worktree_active",
        lambda *_a, **_k: pytest.fail("preadmitted prepare must not call verify_worktree_active"),
    )
    monkeypatch.setattr(guard, "probe_single_mux_session_o1", lambda *_a, **_k: ("absent", None))
    monkeypatch.setattr(
        headed_launcher, "prepare_headed_command",
        lambda argv, **kwargs: ["python", "-I", "-S", "cached.pyz", "--startup-manifest", str(kwargs["startup_manifest"]), "--", *argv],
    )

    parent_birth = process_start_time(os.getpid())
    assert parent_birth is not None
    with launch_seed_state.local_launch_custody():
        reply = launch_seed_native.prepare(
            rec.yaml_path,
            ["copilot", f"--resume={sid}"],
            seed_id=None,
            admission_only=True,
            native_resume_session=sid,
            headed=True,
            preadmit_parent_pid=os.getpid(),
            preadmit_parent_birth=parent_birth,
        )
    assert reply["headed"]["preadmitted"] is True
    assert reply["headed"]["session_id"] == sid
    assert "AGENT_BRIDGE_SESSION_HOST_NONCE" not in reply["environment"]
    manifest_idx = reply["argv"].index("--startup-manifest")
    manifest_path = Path(reply["argv"][manifest_idx + 1])
    assert manifest_path.is_file()


@pytest.mark.skipif(
    os.name != "nt" or shutil.which("pwsh") is None, reason="Windows PowerShell required",
)
def test_mixed_version_contract_without_preadmit_falls_back_to_legacy_callback() -> None:
    from agent_procutil.owned_process import run_caller_owned

    script = Path(__file__).resolve().parents[1] / "scripts" / "native-seed-boundary.ps1"
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    cmd = (
        f". '{script}'; "
        "function Invoke-AwNativeSeedPhase { param($Root, $Arguments, $Runtime, $Environment, $Diagnostics) "
        "  return [pscustomobject]@{ contract='agent-worktrees.native-seed'; version=1; "
        "    backend_preparation_modes=@('direct-v1','headed-live-owner-v1'); "
        "    backend_process_receipts=@('direct-v1','headed-native-child-v1') } }; "
        "$diag = @{}; "
        "$supported = Test-AwHeadedPreparation 'C:\\fake' @{ Python='p'; Bootstrap='b' } -Diagnostics $diag; "
        "ConvertTo-Json -Compress -InputObject @{ supported = $supported; preadmit = [bool]$diag['preadmit_supported'] }"
    )
    result = run_caller_owned(
        [pwsh, "-NoProfile", "-NoLogo", "-Command", cmd],
        timeout=15, max_stdout_bytes=4096, max_stderr_bytes=4096,
    )
    assert result.returncode == 0, result.stderr
    parsed = json.loads(result.stdout)
    assert parsed["supported"] is True
    assert parsed["preadmit"] is False


def test_windows_access_denied_recycled_non_copilot_pid_proves_stale_and_fails_closed_for_copilot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes
    import platform

    class _DeniedKernel32:
        def OpenProcess(self, _access: int, _inherit: bool, _pid: int) -> int:
            return 0

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(sessions, "_get_kernel32", lambda: _DeniedKernel32())
    monkeypatch.setattr(ctypes, "get_last_error", lambda: session_liveness._ERROR_ACCESS_DENIED, raising=False)

    # Recycled PID owned by protected non-Copilot process -> provably False (stale)
    monkeypatch.setattr(session_liveness, "_windows_snapshot_exe_name", lambda _pid: "svchost.exe")
    assert session_liveness.copilot_pid_state(4242) is False

    # Already exited before snapshot -> provably False (stale)
    monkeypatch.setattr(session_liveness, "_windows_snapshot_exe_name", lambda _pid: "")
    assert session_liveness.copilot_pid_state(4242) is False

    # Inaccessible elevated copilot.exe or node.exe -> MUST still fail closed (None)
    monkeypatch.setattr(session_liveness, "_windows_snapshot_exe_name", lambda _pid: "copilot.exe")
    assert session_liveness.copilot_pid_state(4242) is None
    monkeypatch.setattr(session_liveness, "_windows_snapshot_exe_name", lambda _pid: "node.exe")
    assert session_liveness.copilot_pid_state(4242) is None


def test_windows_birth_postdating_stale_lock_beats_unreadable_node_cmdline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale_lock = tmp_path / "inuse.5151.lock"
    stale_lock.write_text("", encoding="utf-8")
    # Set lock mtime far in the past so any current process birth postdates it
    os.utime(stale_lock, (1_700_000_000, 1_700_000_000))

    def _open_process(_access: int, _inherit: bool, _pid: int) -> int:
        return 123

    def _get_exit_code(_h: int, code_ptr: Any) -> bool:
        code_ptr._obj.value = 259
        return True

    def _query_image(_h: int, _flags: int, buf: Any, _size_ptr: Any) -> bool:
        buf.value = r"C:\Program Files\nodejs\node.exe"
        return True

    def _close_handle(_h: int) -> bool:
        return True

    fake_kernel32 = SimpleNamespace(
        OpenProcess=_open_process,
        GetExitCodeProcess=_get_exit_code,
        QueryFullProcessImageNameW=_query_image,
        CloseHandle=_close_handle,
    )

    import platform

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(sessions, "_get_kernel32", lambda: fake_kernel32)
    monkeypatch.setattr(
        session_liveness, "_windows_handle_creation_filetime",
        lambda *_a: (True, session_liveness._WINDOWS_EPOCH_DIFF_100NS + 1_750_000_000 * 10_000_000),
    )
    # Even if node.exe cmdline is unreadable (would return None), birth check proves stale -> False!
    monkeypatch.setattr(session_liveness, "_windows_process_cmdline", lambda _pid: None)
    assert session_liveness.copilot_pid_state(5151, lock_path=stale_lock) is False


def test_probe_single_mux_session_fails_closed_when_endpoint_absent_but_pid_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import platform
    from agent_remote_driver import mux_observation
    from agent_remote_driver.mux_observation_types import Observation

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(mux_observation, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(mux_observation, "_namespace", lambda: "")
    (tmp_path / "wt-livepid.port").write_text("54321\n", encoding="ascii")
    (tmp_path / "wt-livepid.pid").write_text("4242:100\n", encoding="ascii")
    monkeypatch.setattr(mux_observation, "observe_psmux", lambda *_a, **_k: Observation("absent"))
    monkeypatch.setattr(guard, "_psmux_pid_live", lambda _p: True)
    assert guard.probe_single_mux_session_o1("livepid") == ("unknown", None)

    monkeypatch.setattr(guard, "_psmux_pid_live", lambda _p: False)
    assert guard.probe_single_mux_session_o1("livepid") == ("absent", None)


@pytest.mark.skipif(
    os.name != "nt" or shutil.which("pwsh") is None, reason="Windows PowerShell required",
)
def test_powershell_cross_language_fence_birth_and_spaced_path_scrubbing(tmp_path: Path) -> None:
    from agent_procutil.owned_process import run_caller_owned

    script = Path(__file__).resolve().parents[1] / "scripts" / "native-seed-boundary.ps1"
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    record_path = tmp_path / "wt-cross.yaml"
    record_path.write_text("worktree_id: wt-cross\n", encoding="utf-8")
    sid = str(uuid4())

    # 1. Cross-language contention: Python holds worktree + session leases (byte 1 << 30);
    # PowerShell Open-AwNativeWorktreeLaunchFence / Open-AwNativeSessionFence MUST observe contention.
    with guard.launch_fences(record_path, sid, timeout=2.0):
        ps_lock_cmd = (
            f". '{script}'; "
            f"$rec = '{record_path}'; "
            "$wtBlocked = $false; "
            "$s = [IO.File]::Open((Join-Path (Join-Path (Split-Path -Parent $rec) '.launch-fences') 'wt-cross.lock'), "
            "[IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::ReadWrite); "
            "try { try { $s.Lock(1073741824, 1); $s.Unlock(1073741824, 1) } catch [IO.IOException] { $wtBlocked = $true } } "
            "finally { $s.Dispose() }; "
            "$rSpaced = Get-AwAdmissionRefusalReason 'Startup admission refused: bad C:\\Users\\Example User\\private\\wt.yaml' $false @{}; "
            "$rFwd = Get-AwAdmissionRefusalReason 'Startup admission refused: bad C:/Users/example/private/wt.yaml' $false @{}; "
            "ConvertTo-Json -Compress -InputObject @{ wtBlocked = $wtBlocked; spaced = $rSpaced; fwd = $rFwd }"
        )
        res = run_caller_owned(
            [pwsh, "-NoProfile", "-NoLogo", "-Command", ps_lock_cmd],
            timeout=15, max_stdout_bytes=4096, max_stderr_bytes=4096,
        )
        assert res.returncode == 0, res.stderr
        parsed = json.loads(res.stdout)
        assert parsed["wtBlocked"] is True
        assert "Example User" not in parsed["spaced"] and "<local-path>" in parsed["spaced"]
        assert "example" not in parsed["fwd"] and "<local-path>" in parsed["fwd"]

    # 2. Recycled PID birth check in Test-AwNativeOwnershipConfirmed (wrong child_process_start_time
    # AND stale lock file whose LastWriteTimeUtc predates the live process birth).
    state_file = tmp_path / "headed-stale-birth.json"
    state_file.write_text(json.dumps({
        "state": "running", "child_pid": os.getpid(), "child_process_start_time": "1",
    }), encoding="utf-8")
    stale_sid = str(uuid4())
    sdir = tmp_path / "copilot-home" / "session-state" / stale_sid
    sdir.mkdir(parents=True)
    stale_lock = sdir / f"inuse.{os.getpid()}.lock"
    stale_lock.write_text("", encoding="utf-8")
    os.utime(stale_lock, (1_700_000_000, 1_700_000_000))
    ps_birth_cmd = (
        f". '{script}'; "
        f"$env:COPILOT_HOME = '{tmp_path / 'copilot-home'}'; "
        f"$owned = Test-AwNativeOwnershipConfirmed '{stale_sid}' '{state_file}'; "
        "ConvertTo-Json -Compress -InputObject @{ owned = $owned }"
    )
    res2 = run_caller_owned(
        [pwsh, "-NoProfile", "-NoLogo", "-Command", ps_birth_cmd],
        timeout=15, max_stdout_bytes=4096, max_stderr_bytes=4096,
    )
    assert res2.returncode == 0, res2.stderr
    assert json.loads(res2.stdout)["owned"] is False


@pytest.mark.skipif(os.name != "nt", reason="Windows fast setup admission path")
def test_setup_phase_native_resume_bypasses_heavy_verify_worktree_active_and_returns_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_remote_driver.session_host.osutil import process_start_time
    from agent_worktrees import agent_policy, psmux_restore_store

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    tracking_dir = tmp_path / "worktrees"
    sid = str(uuid4())
    session_dir = tmp_path / "session-state" / sid
    session_dir.mkdir(parents=True)
    rec = tracking.create_new_record(
        "wt-setup-fast", "worktree/wt-setup-fast", str(checkout), "demo", "test", "windows", tracking_dir,
    )
    rec.head_session = sid
    rec.sessions = [tracking.SessionEntry(session_id=sid, started_at="2026-12-29T00:00:00")]
    tracking.save_record(rec, rec.yaml_path)

    monkeypatch.chdir(checkout)
    monkeypatch.setenv("PSMUX_PANE", "%3")
    monkeypatch.setenv("PSMUX_SESSION", sessions.mux_session_name("wt-setup-fast"))
    monkeypatch.delenv("PSMUX_TARGET_SESSION", raising=False)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(agent_policy, "require", lambda *_a, **_k: None)
    monkeypatch.setattr(agent_policy, "require_record", lambda *_a, **_k: None)
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path / "session-state")
    monkeypatch.setattr(
        sessions, "verify_worktree_active",
        lambda *_a, **_k: pytest.fail("Windows --phase setup must not call verify_worktree_active"),
    )
    monkeypatch.setattr(
        psmux_restore_store, "other_mux_live",
        lambda *_a, **_k: pytest.fail("Windows --phase setup must not call legacy other_mux_live"),
    )
    monkeypatch.setattr(guard, "probe_single_mux_session_o1", lambda *_a, **_k: ("present", "%3"))

    birth = process_start_time(os.getpid())
    assert birth is not None
    with launch_seed_state.local_launch_custody():
        reply = launch_seed_native.prepare(
            rec.yaml_path,
            ["pwsh", "-NoProfile", "-NoLogo", "-File", "default-setup.ps1"],
            seed_id=None,
            setup=True,
            admission_only=True,
            native_resume_session=sid,
            pid=os.getpid(),
            process_start_time=birth,
        )
    assert reply["version"] == 1
    assert reply["setup_seed_id"] is None
    contract = reply["contract"]
    assert contract["contract"] == "agent-worktrees.native-seed"
    assert contract["version"] == 1
    assert "headed-live-owner-v1" in contract["backend_preparation_modes"]
    assert "preadmitted-manifest-v1" in contract["backend_preadmission_modes"]

    # Foreign PSMux server with identical pane ID (%3) MUST be refused (no cross-server exemption).
    monkeypatch.setenv("PSMUX_SESSION", "wt-foreign-server")
    with launch_seed_state.local_launch_custody():
        with pytest.raises(ValueError, match="refused"):
            launch_seed_native.prepare(
                rec.yaml_path,
                ["pwsh", "-NoProfile", "-NoLogo", "-File", "default-setup.ps1"],
                seed_id=None,
                setup=True,
                admission_only=True,
                native_resume_session=sid,
                pid=os.getpid(),
                process_start_time=birth,
            )

    # Foreign pane (%9) on the matching server MUST also be refused.
    monkeypatch.setenv("PSMUX_SESSION", sessions.mux_session_name("wt-setup-fast"))
    monkeypatch.setenv("PSMUX_PANE", "%9")
    with launch_seed_state.local_launch_custody():
        with pytest.raises(ValueError, match="refused"):
            launch_seed_native.prepare(
                rec.yaml_path,
                ["pwsh", "-NoProfile", "-NoLogo", "-File", "default-setup.ps1"],
                seed_id=None,
                setup=True,
                admission_only=True,
                native_resume_session=sid,
                pid=os.getpid(),
                process_start_time=birth,
            )

    # Unverified caller session (no PSMUX_SESSION / TMUX server PID) MUST fail closed.
    monkeypatch.delenv("PSMUX_SESSION", raising=False)
    monkeypatch.setenv("PSMUX_PANE", "%3")
    with launch_seed_state.local_launch_custody():
        with pytest.raises(ValueError, match="refused"):
            launch_seed_native.prepare(
                rec.yaml_path,
                ["pwsh", "-NoProfile", "-NoLogo", "-File", "default-setup.ps1"],
                seed_id=None,
                setup=True,
                admission_only=True,
                native_resume_session=sid,
                pid=os.getpid(),
                process_start_time=birth,
            )


def test_verified_caller_own_pane_tmux_server_pid_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import platform
    from agent_remote_driver import mux_observation
    from agent_worktrees import locks

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        sessions, "verify_worktree_active",
        lambda *_a, **_k: pytest.fail("verified_caller_own_pane must not sweep processes"),
    )
    monkeypatch.delenv("PSMUX_SESSION", raising=False)
    monkeypatch.delenv("PSMUX_TARGET_SESSION", raising=False)
    monkeypatch.setenv("TMUX_PANE", "%4")
    monkeypatch.delenv("PSMUX_PANE", raising=False)

    data_dir = tmp_path / "psmux-data"
    data_dir.mkdir()
    monkeypatch.setattr(mux_observation, "_data_dir", lambda: data_dir)
    monkeypatch.setattr(mux_observation, "_namespace", lambda: "")

    wt_id = "wt-fallback"
    sess_name = sessions.mux_session_name(wt_id)
    pid_file = data_dir / f"{sess_name}.pid"

    # 1. Missing rendezvous file -> None
    monkeypatch.setenv("TMUX", "127.0.0.1:9999,4242,0")
    monkeypatch.setattr(locks, "process_start_time", lambda pid: "133800000000000000" if pid == 4242 else None)
    assert guard.verified_caller_own_pane(wt_id) is None

    # 2. Malformed rendezvous file -> None
    pid_file.write_text("not-a-pid-entry\n", encoding="ascii")
    assert guard.verified_caller_own_pane(wt_id) is None

    # 3. Matching live PID and exact birth time -> grants pane exemption
    pid_file.write_text("4242:133800000000000000\n", encoding="ascii")
    assert guard.verified_caller_own_pane(wt_id) == "%4"

    # 4. Reused PID (same PID, different birth time) -> None
    monkeypatch.setattr(locks, "process_start_time", lambda pid: "133900000000000000" if pid == 4242 else None)
    assert guard.verified_caller_own_pane(wt_id) is None

    # 5. Mismatched foreign server PID in TMUX -> None
    monkeypatch.setattr(locks, "process_start_time", lambda pid: "133800000000000000" if pid in {4242, 7777} else None)
    monkeypatch.setenv("TMUX", "127.0.0.1:9999,7777,0")
    assert guard.verified_caller_own_pane(wt_id) is None

    # 6. Namespaced data directory uses <namespace>__<session>.pid exclusively
    monkeypatch.setattr(mux_observation, "_namespace", lambda: "iso-ns")
    monkeypatch.setenv("TMUX", "127.0.0.1:9999,4242,0")
    # Unnamespaced file must NOT satisfy a namespaced lookup
    assert guard.verified_caller_own_pane(wt_id) is None
    ns_pid_file = data_dir / f"iso-ns__{sess_name}.pid"
    ns_pid_file.write_text("4242:133800000000000000\n", encoding="ascii")
    assert guard.verified_caller_own_pane(wt_id) == "%4"


def test_posix_native_tmux_preserves_own_pane_exemption_for_preadmitted_prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import platform
    from agent_remote_driver.headed import launcher as headed_launcher
    from agent_remote_driver.session_host.osutil import process_start_time
    from agent_worktrees import agent_policy

    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.delenv("PSMUX_SESSION", raising=False)
    monkeypatch.delenv("PSMUX_TARGET_SESSION", raising=False)
    monkeypatch.delenv("PSMUX_PANE", raising=False)
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,5555,0")
    monkeypatch.setenv("TMUX_PANE", "%7")

    assert guard.verified_caller_own_pane("wt-posix", pane="%7") == "%7"
    assert guard.verified_caller_own_pane("wt-posix") == "%7"

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    tracking_dir = tmp_path / "worktrees"
    sid = str(uuid4())
    (tmp_path / "session-state" / sid).mkdir(parents=True)
    rec = tracking.create_new_record(
        "wt-posix", "worktree/wt-posix", str(checkout), "demo", "test", "linux", tracking_dir,
    )
    rec.head_session = sid
    rec.sessions = [tracking.SessionEntry(session_id=sid, started_at="2026-12-29T00:00:00")]
    tracking.save_record(rec, rec.yaml_path)

    monkeypatch.chdir(checkout)
    monkeypatch.setattr(agent_policy, "require", lambda *_a, **_k: None)
    monkeypatch.setattr(agent_policy, "require_record", lambda *_a, **_k: None)
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path / "session-state")
    monkeypatch.setattr(guard, "probe_single_mux_session_o1", lambda *_a, **_k: ("present", "%7"))
    monkeypatch.setattr(
        headed_launcher, "prepare_headed_command",
        lambda argv, **kwargs: ["python", "-I", "-S", "cached.pyz", "--startup-manifest", str(kwargs["startup_manifest"]), "--", *argv],
    )

    parent_birth = process_start_time(os.getpid())
    assert parent_birth is not None
    with launch_seed_state.local_launch_custody():
        reply = launch_seed_native.prepare(
            rec.yaml_path,
            ["copilot", f"--resume={sid}"],
            seed_id=None,
            admission_only=True,
            native_resume_session=sid,
            headed=True,
            preadmit_parent_pid=os.getpid(),
            preadmit_parent_birth=parent_birth,
            own_pane="%7",
        )
    assert reply["headed"]["preadmitted"] is True
    assert reply["headed"]["session_id"] == sid

    # A different active pane (%9 != %7) on POSIX tmux is still refused.
    monkeypatch.setattr(guard, "probe_single_mux_session_o1", lambda *_a, **_k: ("present", "%9"))
    with launch_seed_state.local_launch_custody():
        with pytest.raises(ValueError, match="refused"):
            launch_seed_native.prepare(
                rec.yaml_path,
                ["copilot", f"--resume={sid}"],
                seed_id=None,
                admission_only=True,
                native_resume_session=sid,
                headed=True,
                preadmit_parent_pid=os.getpid(),
                preadmit_parent_birth=parent_birth,
                own_pane="%7",
            )


