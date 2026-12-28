"""Identity-pinned, fail-closed CLI/mux session retirement for ``agent-worktrees``."""

from __future__ import annotations

import argparse
from contextlib import nullcontext, redirect_stdout
import math
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
from typing import Any

from agent_procutil import no_window_kwargs

from . import activity, locks, managed_mux_registry, output, psmux_restore_store, reclaim, sessions, tracking
from . import config as cfg
from .mux_list_result import MuxObservationUnavailable
from .push_timeout import ObservationUnavailable
from .session_end_helpers import (
    TranscriptFold,
    copilot_still_alive as _copilot_still_alive,
    corroborate_linux_session_ownership,
    expected_incarnation_still_alive,
    finalize_lock_for_record,
    finite_timeout as _finite_timeout,
    list_session_panes,
    query_psmux_client_version,
    resolve_psmux_pane_target,
    restore_prior_stop_state,
    verify_expected_incarnation,
)

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")


def _fail(
    code: str,
    error: str,
    *,
    worktree_id: str,
    session_id: str,
    dry_run: bool = False,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "code": code,
        "error": error,
        "worktree_id": worktree_id,
        "session_id": session_id,
        "dry_run": dry_run,
    }
    if extra:
        payload.update(extra)
    return payload


def _list_session_panes(session_name: str, mux_bin: str) -> list[dict[str, Any]] | None:
    return list_session_panes(session_name, mux_bin)


def transcript_busy_reason(session_id: str, *, state_dir: Path | None = None) -> str | None:
    """Corroborate busyness by streaming Copilot's local transcript (never proves idle alone)."""
    root = state_dir if state_dir is not None else sessions._session_state_dir()
    return TranscriptFold(root / session_id / "events.jsonl").refresh()


def _mux_send_keys_pinned(target: str, mux_bin: str, keys: str) -> bool:
    try:
        result = subprocess.run(
            [mux_bin, "send-keys", "-t", target, keys],
            capture_output=True,
            timeout=5,
            **no_window_kwargs(),
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _mux_kill_pane_pinned(target: str, mux_bin: str) -> bool:
    try:
        result = subprocess.run(
            [mux_bin, "kill-pane", "-t", target],
            capture_output=True,
            timeout=5,
            **no_window_kwargs(),
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _finalize_lock_for_record(record: tracking.WorktreeRecord) -> Any | None:
    return finalize_lock_for_record(record)


def end_exact_cli_session(
    worktree_id: str,
    session_id: str,
    *,
    dry_run: bool = False,
    force: bool = False,
    settle_timeout: float = 6.0,
    mux: str | None = None,
    expected_pid: int | None = None,
    expected_started_at: float | None = None,
    absent_only: bool = False,
) -> dict[str, Any]:
    """Retire one exact detached local CLI/mux session while preserving workspace and history.

    Supported on Windows (psmux) and Linux (tmux); fails closed on macOS where
    ``/proc`` process ancestry is unavailable.

    ``force`` switches retirement from graceful double/triple Ctrl-C to hard
    pinned-pane kill ONLY after every identity, custody, attachment, topology,
    and busyness check has passed. ``force`` never bypasses identity, custody,
    or live-use protection.
    """
    if sys.platform == "darwin":
        return _fail(
            "native_end_owner_unsupported",
            "Identity-pinned CLI/mux retirement is supported on Windows and Linux only",
            worktree_id=str(worktree_id),
            session_id=str(session_id),
            dry_run=dry_run,
        )
    if (
        not isinstance(worktree_id, str)
        or _ID_PATTERN.fullmatch(worktree_id) is None
        or ".." in worktree_id
    ):
        return _fail(
            "expected_native_mismatch",
            "Invalid exact worktree_id",
            worktree_id=str(worktree_id),
            session_id=str(session_id),
            dry_run=dry_run,
        )
    if (
        not isinstance(session_id, str)
        or _ID_PATTERN.fullmatch(session_id) is None
        or ".." in session_id
    ):
        return _fail(
            "expected_native_mismatch",
            "Invalid exact native session_id",
            worktree_id=worktree_id,
            session_id=str(session_id),
            dry_run=dry_run,
        )

    if (
        isinstance(settle_timeout, bool)
        or not isinstance(settle_timeout, (int, float))
        or not math.isfinite(float(settle_timeout))
        or float(settle_timeout) < 0.0
    ):
        return _fail(
            "expected_native_mismatch",
            f"Invalid settle_timeout {settle_timeout!r}: must be a finite non-negative number",
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=dry_run,
        )

    tracking_path = cfg.tracking_dir()
    yaml_path = tracking_path / f"{worktree_id}.yaml"
    if not yaml_path.is_file():
        return _fail(
            "native_end_owner_unsupported",
            f"Worktree {worktree_id} has no tracked owner record",
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=dry_run,
        )
    try:
        initial_rec = tracking.load_record(yaml_path)
    except (OSError, ValueError) as exc:
        return _fail(
            "native_end_owner_unavailable",
            f"Worktree record unreadable: {exc}",
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=dry_run,
        )

    if dry_run:
        lock_cm: Any = nullcontext()
    else:
        resolved_lock = _finalize_lock_for_record(initial_rec)
        if resolved_lock is None:
            return _fail(
                "native_end_owner_unavailable",
                f"Could not resolve lifecycle lock for worktree {worktree_id}",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=False,
            )
        lock_cm = resolved_lock
    try:
        with lock_cm:
            return _end_locked(
                yaml_path,
                worktree_id,
                session_id,
                dry_run=dry_run,
                force=force,
                settle_timeout=max(0.5, float(settle_timeout)),
                mux=mux,
                expected_pid=expected_pid,
                expected_started_at=expected_started_at,
                absent_only=absent_only,
            )
    except TimeoutError:
        return _fail(
            "native_end_lifecycle_busy",
            f"Worktree {worktree_id} lifecycle lock is busy",
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=dry_run,
        )


def _end_locked(
    yaml_path: Path,
    worktree_id: str,
    session_id: str,
    *,
    dry_run: bool,
    force: bool,
    settle_timeout: float,
    mux: str | None,
    expected_pid: int | None = None,
    expected_started_at: float | None = None,
    absent_only: bool = False,
) -> dict[str, Any]:
    def _load_and_check_record_custody() -> tuple[tracking.WorktreeRecord | None, dict[str, Any] | None]:
        """Reload worktree tracking record (under _RecordLock for mutations) and verify custody."""
        rec_lock: Any = nullcontext() if dry_run else tracking._RecordLock(yaml_path, require_sidecar=True)
        try:
            with rec_lock:
                if not yaml_path.is_file():
                    return None, _fail(
                        "native_end_owner_unsupported",
                        f"Worktree {worktree_id} record no longer exists",
                        worktree_id=worktree_id,
                        session_id=session_id,
                        dry_run=dry_run,
                    )
                fresh_rec = tracking.load_record(yaml_path)
        except (OSError, ValueError, TimeoutError) as exc:
            return None, _fail(
                "native_end_owner_unavailable",
                f"Worktree record unreadable: {exc}",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=dry_run,
            )
        if fresh_rec.kind == "system":
            return None, _fail(
                "native_end_custody_held",
                "Daemon-owned system worktree sessions cannot be ended via CLI/mux end",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=dry_run,
            )
        if fresh_rec.kind == "bridge":
            return None, _fail(
                "native_end_owner_unsupported",
                "Bridge-managed ACP worktrees must be ended via managed exact end",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=dry_run,
            )
        if fresh_rec.pending_handoffs:
            return None, _fail(
                "native_end_custody_held",
                f"Worktree {worktree_id} has a pending handoff cutover",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=dry_run,
            )
        head_sid = fresh_rec.resolved_head_session
        if head_sid and head_sid != session_id:
            head_entry = fresh_rec.session_entry(head_sid)
            if head_entry is None or (not head_entry.ended_at and head_entry.state == "active"):
                return None, _fail(
                    "expected_native_mismatch",
                    f"Worktree {worktree_id} head belongs to successor session {head_sid}",
                    worktree_id=worktree_id,
                    session_id=session_id,
                    dry_run=dry_run,
                )
        return fresh_rec, None

    rec, rec_err = _load_and_check_record_custody()
    if rec_err is not None:
        return rec_err
    assert rec is not None

    mux_name = sessions.mux_session_name(worktree_id)
    mux_bin = sessions._mux_bin(mux)
    active_project = rec.repo or cfg.active_project()

    # Cross-project/worktree manager mapping mismatch guard (NEVER bypassed by force).
    mapping = managed_mux_registry.live_mapping_for_session(mux_name)
    if isinstance(mapping, dict):
        mapped_wt = mapping.get("worktree_id")
        mapped_proj = mapping.get("project")
        if (mapped_wt and mapped_wt != worktree_id) or (
            mapped_proj and active_project and mapped_proj != active_project
        ):
            return _fail(
                "expected_native_mismatch",
                "Mux session mapping belongs to a different worktree or project",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=dry_run,
            )

    def _observe_mux() -> Any:
        try:
            statuses = sessions.mux_status_many([worktree_id], strict=True)
        except (MuxObservationUnavailable, OSError, RuntimeError):
            return None
        info = statuses.get(worktree_id)
        if info is None or not info.observed:
            return None
        return info

    info = _observe_mux()
    if info is None:
        return _fail(
            "native_end_owner_unavailable",
            "Mux liveness and attachment state could not be strictly verified",
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=dry_run,
        )

    def _confirm_absent_without_mux() -> dict[str, Any]:
        """Verify strict process absence whenever the mux session is not present."""
        try:
            # Omit worktree_path CWD filtering so a live exact session running outside
            # the tracked worktree CWD is never hidden and falsely reported already_gone.
            bound = reclaim.resolve_bound_copilots(
                worktree_id=worktree_id,
                worktree_path=None,
                session_ids=[session_id],
                strict=True,
            )
        except (ObservationUnavailable, OSError, ValueError) as exc:
            return _fail(
                "native_end_owner_unavailable",
                f"Could not verify process absence for {session_id}: {exc}",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=dry_run,
            )
        if bound:
            return _fail(
                "native_end_owner_unsupported",
                f"Session {session_id} is live outside a local mux session",
                worktree_id=worktree_id, session_id=session_id, dry_run=dry_run,
            )
        inc_alive, inc_reason = expected_incarnation_still_alive(expected_pid, expected_started_at)
        if inc_alive:
            return _fail(
                "native_end_owner_unsupported",
                inc_reason or f"Pinned process PID {expected_pid} is still alive",
                worktree_id=worktree_id, session_id=session_id, dry_run=dry_run,
            )
        # Confirmed absent: dry-run stays strictly read-only; for a real request targeting
        # this worktree's current head with a retained last-live snapshot, persist generation-
        # scoped Stop intent under FinalizeLock so hibernate-restore will not restart it.
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "would_end": False,
                "already_gone": True,
                "worktree_id": worktree_id,
                "session_id": session_id,
                "mux_session": mux_name,
                "pane_id": None,
                "method": "already_gone",
            }
        fresh_rec, fresh_err = _load_and_check_record_custody()
        if fresh_err is not None:
            return fresh_err
        assert fresh_rec is not None
        live_snap = psmux_restore_store.load_last_live(worktree_id, project=active_project)
        snap_head = live_snap.get("head_session_id") if isinstance(live_snap, dict) else None
        if (
            fresh_rec.resolved_head_session == session_id
            and live_snap is not None
            and (snap_head is None or snap_head == session_id)
        ):
            prior_state: dict[str, Any] = {}
            attempt_token = secrets.token_hex(16)
            try:
                psmux_restore_store.record_explicit_stop(
                    worktree_id,
                    project=active_project,
                    head_session_id=session_id,
                    strict=True,
                    attempt_token=attempt_token,
                    prior_out=prior_state,
                )
            except Exception as exc:
                return _fail(
                    "native_end_unconfirmed",
                    f"Could not persist generation-scoped stop intent for absent head: {exc}",
                    worktree_id=worktree_id,
                    session_id=session_id,
                    dry_run=False,
                )
            prior_stop = prior_state.get("prior_stop") if isinstance(prior_state.get("prior_stop"), bytes) else None
            prior_live = prior_state.get("prior_live") if isinstance(prior_state.get("prior_live"), dict) else None
            post_rec, post_err = _load_and_check_record_custody()
            if post_err is not None or post_rec is None or post_rec.resolved_head_session != session_id:
                restore_prior_stop_state(
                    worktree_id,
                    active_project,
                    prior_stop=prior_stop,
                    attempt_token=attempt_token,
                    prior_live=prior_live,
                )
                return post_err or _fail(
                    "expected_native_mismatch",
                    f"Worktree {worktree_id} head changed while persisting stop intent",
                    worktree_id=worktree_id,
                    session_id=session_id,
                    dry_run=False,
                )
            post_mux = _observe_mux()
            if post_mux is None or post_mux.exists:
                restore_prior_stop_state(
                    worktree_id,
                    active_project,
                    prior_stop=prior_stop,
                    attempt_token=attempt_token,
                    prior_live=prior_live,
                )
                return _fail(
                    "expected_native_mismatch" if post_mux is not None else "native_end_owner_unavailable",
                    f"Mux state changed for {worktree_id} while persisting stop intent",
                    worktree_id=worktree_id,
                    session_id=session_id,
                    dry_run=False,
                )
        return {
            "ok": True,
            "dry_run": False,
            "ended": True,
            "already_gone": True,
            "worktree_id": worktree_id,
            "session_id": session_id,
            "mux_session": mux_name,
            "pane_id": None,
            "method": "already_gone",
        }

    if not info.exists:
        return _confirm_absent_without_mux()
    if absent_only:
        return _fail(
            "expected_native_mismatch",
            f"Registered process incarnation for {session_id} could not be verified; refusing to signal live mux",
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=dry_run,
        )

    def _verify_live_pin(
        expected_pid: int | None = None,
        expected_start: str | None = None,
        expected_pane_id: str | None = None,
        expected_incarnation: str | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Re-check attachment, exact binding, and whole-session topology."""
        cur_info = _observe_mux()
        if cur_info is None:
            return None, _fail(
                "native_end_owner_unavailable",
                "Mux attachment state could not be verified",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=dry_run,
            )
        if not cur_info.exists:
            return {"already_exited": True}, None
        # Attachment protection (NEVER bypassed by force).
        if cur_info.clients is None or cur_info.clients > 0:
            detail = (
                "Mux session has an attached interactive client"
                if cur_info.clients is not None
                else "Mux attachment count is unknown; refusing to end potentially attached session"
            )
            return None, _fail(
                "native_end_attached",
                detail,
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=dry_run,
                extra={"attached_clients": cur_info.clients},
            )
        binding = sessions.mux_binding_for_session(
            session_id,
            mux=mux,
            expected_session_name=mux_name,
            include_incarnation=True,
        )
        if not isinstance(binding, dict):
            return None, _fail(
                "expected_native_mismatch",
                f"Mux session {mux_name} does not uniquely host native session {session_id}",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=dry_run,
            )
        panes = _list_session_panes(mux_name, mux_bin)
        if panes is None:
            return None, _fail(
                "native_end_owner_unavailable",
                f"Could not inspect pane topology for mux session {mux_name}",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=dry_run,
            )
        if len(panes) != 1:
            return None, _fail(
                "native_end_shared_mux",
                f"Mux session {mux_name} has {len(panes)} panes; refusing to splash onto sibling panes",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=dry_run,
                extra={"pane_count": len(panes)},
            )
        sole = panes[0]
        linked_sessions = sole.get("linked_sessions")
        if isinstance(linked_sessions, list) and linked_sessions:
            return None, _fail(
                "native_end_shared_mux",
                f"Mux pane {sole['pane_id']} is linked into another session ({', '.join(linked_sessions)})",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=dry_run,
                extra={"linked_sessions": linked_sessions},
            )
        if (
            sole["pane_id"] != binding.get("pane_id")
            or sole["pane_pid"] != binding.get("pane_pid")
            or sole["session_incarnation"] != binding.get("session_incarnation")
        ):
            return None, _fail(
                "expected_native_mismatch",
                f"Mux pane identity changed for {mux_name}",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=dry_run,
            )
        if expected_pid is not None and (
            binding.get("copilot_pid") != expected_pid
            or binding.get("copilot_start_time") != expected_start
            or sole["pane_id"] != expected_pane_id
            or sole["session_incarnation"] != expected_incarnation
        ):
            return None, _fail(
                "expected_native_mismatch",
                f"Native session incarnation changed in {mux_name} before signaling",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=dry_run,
            )
        from agent_remote_driver.mux_creation import is_psmux as _is_psmux

        named = sessions._mux_named_session_target(mux_name, mux_bin)
        # On tmux, bare %N pane IDs are globally unique and immutable across pane moves/swaps.
        # On psmux, select version-validated syntax (3.3.x -> session:%id; 3.4.x + 3.4.x ->
        # session:.%id; 3.4.x + retained 3.3.x or unrecognized -> refuse before Stop write).
        if _is_psmux(mux_bin):
            client_ver = query_psmux_client_version(mux_bin)
            server_ver = sole.get("server_version")
            resolved_target, ver_err = resolve_psmux_pane_target(
                named,
                str(sole["pane_id"]),
                client_version=client_ver,
                server_version=server_ver if isinstance(server_ver, str) else None,
            )
            if ver_err is not None or resolved_target is None:
                return None, _fail(
                    "native_end_owner_unsupported",
                    ver_err or "Unsupported PSMux client/server version",
                    worktree_id=worktree_id,
                    session_id=session_id,
                    dry_run=dry_run,
                )
            pinned_target = resolved_target
        else:
            pinned_target = str(sole["pane_id"])
        return {
            "already_exited": False,
            "pane_id": sole["pane_id"],
            "pinned_target": pinned_target,
            "session_incarnation": sole["session_incarnation"],
            "copilot_pid": int(binding["copilot_pid"]),
            "copilot_start_time": str(binding["copilot_start_time"]),
        }, None

    pin, err = _verify_live_pin()
    if err is not None:
        return err
    assert pin is not None
    if pin.get("already_exited"):
        return _confirm_absent_without_mux()

    # Validate caller-supplied registered process incarnation and Linux hold ownership
    # BEFORE persisting Stop intent or signaling.
    inc_err = verify_expected_incarnation(
        int(pin["copilot_pid"]),
        expected_pid=expected_pid,
        expected_started_at=expected_started_at,
    ) or corroborate_linux_session_ownership(
        session_id,
        int(pin["copilot_pid"]),
        str(pin["copilot_start_time"]),
        expected_pid=expected_pid,
    )
    if inc_err is not None:
        return _fail(
            "expected_native_mismatch", inc_err,
            worktree_id=worktree_id, session_id=session_id, dry_run=dry_run,
        )

    # Owning-boundary transcript quiescence verification (NEVER bypassed by force).
    transcript_fold = TranscriptFold(
        sessions._session_state_dir() / session_id / "events.jsonl",
        require_quiescence=True,
    )
    busy_reason = transcript_fold.refresh()
    if busy_reason is not None:
        return _fail(
            "native_end_owner_unavailable"
            if busy_reason in {"no transcript evidence of quiescence", "no confirmed quiescent turn boundary in transcript"}
            else "native_end_busy",
            f"Session {session_id} is not eligible ({busy_reason})",
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=dry_run,
        )

    pane_id = str(pin["pane_id"])
    pinned_target = str(pin["pinned_target"])
    incarnation = str(pin["session_incarnation"])
    copilot_pid = int(pin["copilot_pid"])
    copilot_start = str(pin["copilot_start_time"])

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "would_end": True,
            "already_gone": False,
            "worktree_id": worktree_id,
            "session_id": session_id,
            "mux_session": mux_name,
            "pane_id": pane_id,
            "method": "hard" if force else "graceful",
        }

    # Generation-scoped Stop intent recorded ONLY after all checks pass under lock.
    # Capture prior marker + last_live INSIDE record_explicit_stop's lock critical section
    # and stamp a unique attempt_token so pre-signal rollback can never erase a concurrent Stop.
    prior_state: dict[str, Any] = {}
    attempt_token = secrets.token_hex(16)
    try:
        psmux_restore_store.record_explicit_stop(
            worktree_id,
            project=active_project,
            head_session_id=session_id,
            strict=True,
            attempt_token=attempt_token,
            prior_out=prior_state,
        )
    except Exception as exc:
        return _fail(
            "native_end_unconfirmed",
            f"Could not persist generation-scoped stop intent: {exc}",
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=False,
        )
    prior_stop = prior_state.get("prior_stop") if isinstance(prior_state.get("prior_stop"), bytes) else None
    prior_live = prior_state.get("prior_live") if isinstance(prior_state.get("prior_live"), dict) else None

    # Revalidate custody, transcript obligations, and THEN live pane identity
    # immediately before signaling; roll back Stop intent on any pre-signal refusal.
    _fresh_rec, post_custody_err = _load_and_check_record_custody()
    if post_custody_err is not None:
        restore_prior_stop_state(
            worktree_id, active_project,
            prior_stop=prior_stop, attempt_token=attempt_token, prior_live=prior_live,
        )
        return post_custody_err
    post_busy = transcript_fold.refresh()
    if post_busy is not None:
        restore_prior_stop_state(
            worktree_id, active_project,
            prior_stop=prior_stop, attempt_token=attempt_token, prior_live=prior_live,
        )
        return _fail(
            "native_end_busy",
            f"Session {session_id} became busy before signaling ({post_busy})",
            worktree_id=worktree_id, session_id=session_id, dry_run=False,
        )
    post_stop_pin, post_stop_err = _verify_live_pin(
        expected_pid=copilot_pid, expected_start=copilot_start,
        expected_pane_id=pane_id, expected_incarnation=incarnation,
    )
    if post_stop_err is not None:
        restore_prior_stop_state(
            worktree_id, active_project,
            prior_stop=prior_stop, attempt_token=attempt_token, prior_live=prior_live,
        )
        return post_stop_err
    if not (post_stop_pin is not None and post_stop_pin.get("already_exited")):
        # Fast incremental transcript check after _verify_live_pin probes, immediately
        # before the first signal/kill so work starting during pin probes still aborts.
        final_busy = transcript_fold.refresh()
        if final_busy is not None:
            restore_prior_stop_state(
                worktree_id, active_project,
                prior_stop=prior_stop, attempt_token=attempt_token, prior_live=prior_live,
            )
            return _fail(
                "native_end_busy",
                f"Session {session_id} became busy during final pin verification ({final_busy})",
                worktree_id=worktree_id, session_id=session_id, dry_run=False,
            )

    def _confirmed_gone() -> bool:
        cur = _observe_mux()
        if cur is None or cur.exists:
            return False
        return not _copilot_still_alive(copilot_pid, copilot_start)

    def _wait_gone(window: float) -> bool:
        deadline = time.monotonic() + max(window, 0.0)
        while time.monotonic() < deadline:
            if _confirmed_gone():
                return True
            time.sleep(0.15)
        return _confirmed_gone()

    def _check_settling_original_pane() -> tuple[bool, dict[str, Any] | None]:
        """When native Copilot already exited, verify only the original pane is settling."""
        if _copilot_still_alive(copilot_pid, copilot_start):
            return False, None
        cur_info = _observe_mux()
        if cur_info is None:
            return True, _fail(
                "native_end_owner_unavailable",
                "Mux state could not be verified while pane was settling",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=False,
            )
        if not cur_info.exists:
            return True, None
        panes = _list_session_panes(mux_name, mux_bin)
        if panes is None:
            return True, _fail(
                "native_end_owner_unavailable",
                f"Could not inspect settling pane topology for {mux_name}",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=False,
            )
        if (
            len(panes) == 1
            and panes[0]["pane_id"] == pane_id
            and panes[0]["session_incarnation"] == incarnation
        ):
            # Original pane wrapper is still finishing exit; send no further keys and wait.
            return True, None
        return True, _fail(
            "expected_native_mismatch",
            f"Mux session {mux_name} changed panes after native process exited",
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=False,
        )

    method = "hard" if force else "graceful"
    if post_stop_pin is not None and post_stop_pin.get("already_exited"):
        gone = _wait_gone(1.0)
    else:
        assert post_stop_pin is not None
        pinned_target = str(post_stop_pin["pinned_target"])
        if force:
            # Hard teardown targets ONLY the freshly verified pinned sole pane.
            _mux_kill_pane_pinned(pinned_target, mux_bin)
            gone = _wait_gone(1.5)
        else:
            # Graceful double/conditional-triple Ctrl-C; NEVER silently hard-kills on timeout.
            # Run custody/transcript checks BEFORE sleeping only the remaining portion of the
            # 350ms target gap so slower probes never push Ctrl-C #2 past Copilot's 300-800ms
            # double-interrupt window, then run final _verify_live_pin immediately before Ctrl-C #2.
            t_ctrl_c_1 = time.monotonic()
            if not _mux_send_keys_pinned(pinned_target, mux_bin, "C-c"):
                gone = _confirmed_gone()
            else:
                native_exited, settle_err = _check_settling_original_pane()
                if settle_err is not None:
                    return settle_err
                if native_exited:
                    gone = _wait_gone(settle_timeout)
                else:
                    _r2, mid_custody_err = _load_and_check_record_custody()
                    if mid_custody_err is not None:
                        return mid_custody_err
                    mid_busy = transcript_fold.refresh()
                    if mid_busy is not None:
                        return _fail(
                            "native_end_busy",
                            f"Session {session_id} became busy during graceful quit ({mid_busy})",
                            worktree_id=worktree_id,
                            session_id=session_id,
                            dry_run=False,
                        )
                    gap_remaining = 0.35 - (time.monotonic() - t_ctrl_c_1)
                    if gap_remaining > 0.0:
                        time.sleep(gap_remaining)
                    recheck, re_err = _verify_live_pin(
                        expected_pid=copilot_pid, expected_start=copilot_start,
                        expected_pane_id=pane_id, expected_incarnation=incarnation,
                    )
                    if re_err is not None:
                        return re_err
                    if recheck is not None and recheck.get("already_exited"):
                        gone = _wait_gone(1.0)
                    else:
                        mid_busy_pin = transcript_fold.refresh()
                        if mid_busy_pin is not None:
                            return _fail(
                                "native_end_busy",
                                f"Session {session_id} became busy during graceful quit ({mid_busy_pin})",
                                worktree_id=worktree_id, session_id=session_id, dry_run=False,
                            )
                        assert recheck is not None
                        pinned_target = str(recheck["pinned_target"])
                        t_ctrl_c_2 = time.monotonic()
                        _mux_send_keys_pinned(pinned_target, mux_bin, "C-c")
                        window_missed = (t_ctrl_c_2 - t_ctrl_c_1) > 0.75
                        first_window = 0.0 if window_missed else min(1.5, settle_timeout)
                        gone = _confirmed_gone() if window_missed else _wait_gone(first_window)
                        if not gone:
                            native_exited2, settle_err2 = _check_settling_original_pane()
                            if settle_err2 is not None:
                                return settle_err2
                            if native_exited2:
                                gone = _wait_gone(max(settle_timeout - first_window, 0.0))
                            else:
                                _r3, mid_custody_err2 = _load_and_check_record_custody()
                                if mid_custody_err2 is not None:
                                    return mid_custody_err2
                                mid_busy2 = transcript_fold.refresh()
                                if mid_busy2 is not None:
                                    return _fail(
                                        "native_end_busy",
                                        f"Session {session_id} became busy during graceful quit ({mid_busy2})",
                                        worktree_id=worktree_id, session_id=session_id, dry_run=False,
                                    )
                                if window_missed:
                                    pair_gap = 0.35 - (time.monotonic() - t_ctrl_c_2)
                                    if pair_gap > 0.0:
                                        time.sleep(pair_gap)
                                recheck2, re_err2 = _verify_live_pin(
                                    expected_pid=copilot_pid, expected_start=copilot_start,
                                    expected_pane_id=pane_id, expected_incarnation=incarnation,
                                )
                                if re_err2 is not None:
                                    return re_err2
                                if recheck2 is not None and recheck2.get("already_exited"):
                                    gone = _wait_gone(1.0)
                                else:
                                    mid_busy_pin2 = transcript_fold.refresh()
                                    if mid_busy_pin2 is not None:
                                        return _fail(
                                            "native_end_busy",
                                            f"Session {session_id} became busy during graceful quit ({mid_busy_pin2})",
                                            worktree_id=worktree_id, session_id=session_id, dry_run=False,
                                        )
                                    assert recheck2 is not None
                                    pinned_target = str(recheck2["pinned_target"])
                                    _mux_send_keys_pinned(pinned_target, mux_bin, "C-c")
                                    gone = _wait_gone(max(settle_timeout - first_window, 0.0))

    if not gone:
        return _fail(
            "native_end_unconfirmed",
            (
                "Graceful quit timed out; inspect session or retry with --force "
                "for hard mux teardown"
                if not force
                else "Hard mux teardown could not confirm process and mux exit"
            ),
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=False,
        )

    # Only clear lock residue for our confirmed-dead exact PID (never a recycled PID).
    if locks.process_start_time(copilot_pid) is None:
        lock_file = sessions._session_state_dir() / session_id / f"inuse.{copilot_pid}.lock"
        try:
            lock_file.unlink(missing_ok=True)
        except OSError:
            pass

    try:
        tracking.stamp_mux_live(worktree_id, False, sync=True)
    except Exception:
        pass
    try:
        activity.log_event(
            "mux_session_ended",
            worktree_id=worktree_id,
            session_id=session_id,
            pane_id=pane_id,
            method=method,
        )
    except Exception:
        pass
    return {
        "ok": True,
        "dry_run": False,
        "ended": True,
        "already_gone": False,
        "worktree_id": worktree_id,
        "session_id": session_id,
        "mux_session": mux_name,
        "pane_id": pane_id,
        "method": method,
    }


def add_parsers(sub: argparse._SubParsersAction[Any]) -> None:
    p = sub.add_parser(
        "end-session",
        help="Safely retire one exact detached CLI/mux session while preserving workspace and history",
    )
    p.add_argument("worktree_id", help="Exact tracked worktree id")
    p.add_argument("--session-id", required=True, help="Exact native Copilot session id to retire")
    p.add_argument("--dry-run", action="store_true", help="Evaluate eligibility without signaling or writing state")
    p.add_argument("--force", action="store_true", help="Hard-kill pinned sole pane after all identity, custody, attachment, and busyness checks pass")
    p.add_argument("--settle-timeout", type=_finite_timeout, default=6.0, help="Seconds to wait for graceful Ctrl-C quit (default: 6.0)")
    p.add_argument("--expected-pid", type=int, default=None, help="Expected live Copilot PID to pin before signaling")
    p.add_argument("--expected-started-at", type=_finite_timeout, default=None, help="Expected live Copilot process create_time epoch seconds")
    p.add_argument("--absent-only", action="store_true", help="Confirm absence only; refuse if a live mux session is present")
    p.add_argument("--json", action="store_true", help="Emit a single JSON result object")


add_parser = add_parsers


def cmd_end_session(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    # Keep stdout strictly pure JSON in --json mode so incidental lifecycle warnings
    # (such as breaking a stale FinalizeLock) never corrupt callers' JSON parsing.
    with redirect_stdout(sys.stderr) if as_json else nullcontext():
        payload = end_exact_cli_session(
            args.worktree_id,
            args.session_id,
            dry_run=bool(getattr(args, "dry_run", False)),
            force=bool(getattr(args, "force", False)),
            settle_timeout=float(getattr(args, "settle_timeout", 6.0)),
            expected_pid=getattr(args, "expected_pid", None),
            expected_started_at=getattr(args, "expected_started_at", None),
            absent_only=bool(getattr(args, "absent_only", False)),
        )
    if as_json:
        output._json_output(payload)
        return 0 if payload.get("ok") else 1
    if not payload.get("ok"):
        output.error(f"{args.worktree_id}: {payload.get('error')} ({payload.get('code')})")
        return 1
    if payload.get("dry_run"):
        action = "already gone (no-op)" if payload.get("already_gone") else f"would end ({payload.get('method')})"
        print(f"{args.worktree_id}: {action}")
        return 0
    print(f"{args.worktree_id}: session {args.session_id} ended ({payload.get('method')}).")
    return 0
