"""Identity-pinned, fail-closed CLI/mux session retirement for ``agent-worktrees``."""

from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import re
import subprocess
import time
from typing import Any

from agent_procutil import no_window_kwargs

from . import activity, locks, managed_mux_registry, output, psmux_restore_store, reclaim, sessions, tracking
from . import config as cfg
from .mux_list_result import MuxObservationUnavailable
from .push_timeout import ObservationUnavailable

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
_BUSY_EVENT_TYPES = frozenset({
    "user.message",
    "assistant.turn_start",
    "assistant.message",
    "assistant.reasoning",
    "tool.execution_start",
    "tool.execution_complete",
    "permission.requested",
})
_SETTLED_EVENT_TYPES = frozenset({"assistant.turn_end", "assistant.idle", "session.idle"})
_BOUNDARY_EVENT_TYPES = frozenset({"session.start", "session.resume", "session.handoff"})
_INPUT_REQUESTED_TYPES = frozenset({"elicitation.requested", "user_input.requested"})
_INPUT_COMPLETED_TYPES = frozenset({"elicitation.completed", "user_input.completed"})
_INPUT_CLEARED_TYPES = frozenset({"session.shutdown", "session.error", "session.idle", "assistant.idle"})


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
    """List every pane across every window in ``session_name`` with its incarnation."""
    fmt = "#{session_name}\t#{window_index}.#{pane_index}\t#{pane_id}\t#{pane_pid}\t#{session_id}:#{session_created}"
    try:
        result = subprocess.run(
            [mux_bin, "list-panes", "-a", "-F", fmt],
            capture_output=True,
            text=True,
            timeout=5,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    panes: list[dict[str, Any]] = []
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 5:
            continue
        found_session, window_pane, pane_id, pane_pid_raw, incarnation = parts
        if found_session != session_name:
            continue
        obj_id, _, created = incarnation.rpartition(":")
        if not window_pane or not pane_id or not obj_id or not created.isdecimal():
            return None
        try:
            pane_pid = int(pane_pid_raw)
        except ValueError:
            return None
        panes.append({
            "session_name": found_session,
            "window_pane": window_pane,
            "pane_id": pane_id,
            "pane_pid": pane_pid,
            "session_incarnation": incarnation,
        })
    return panes


class _TranscriptFold:
    """Incremental streaming transcript fold reusable across pre- and post-persist checks."""

    def __init__(self, events_path: Path) -> None:
        self._path = events_path
        self._offset = 0
        self._open_tools: set[str] = set()
        self._open_subagents: set[str] = set()
        self._pending_permissions: set[str] = set()
        self._pending_inputs: set[str] = set()
        self._busy = False
        self._saw_any = False

    def _reset(self) -> None:
        self._open_tools.clear()
        self._open_subagents.clear()
        self._pending_permissions.clear()
        self._pending_inputs.clear()
        self._busy = False

    def refresh(self) -> str | None:
        try:
            if not self._path.is_file():
                return None
            size = self._path.stat().st_size
            if size < self._offset:
                self._offset = 0
                self._saw_any = False
                self._reset()
            with self._path.open("rb") as handle:
                if self._offset:
                    handle.seek(self._offset)
                for raw_line in handle:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    self._saw_any = True
                    etype = ev.get("type")
                    raw_data = ev.get("data")
                    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
                    sub_id = ev.get("agentId") or data.get("agentId")
                    subagent = bool(sub_id or data.get("parentToolCallId"))
                    if etype in _BOUNDARY_EVENT_TYPES and not subagent:
                        self._reset()
                    call_id = data.get("toolCallId")
                    req_id = data.get("requestId")
                    if etype == "subagent.started":
                        marker = str(sub_id or call_id or ev.get("id") or "")
                        if marker:
                            self._open_subagents.add(marker)
                    elif etype in {"subagent.completed", "subagent.failed"}:
                        for key in (sub_id, call_id):
                            if key:
                                self._open_subagents.discard(str(key))
                    elif etype == "tool.execution_start" and isinstance(call_id, str) and call_id:
                        if data.get("toolName") == "ask_user" and not subagent:
                            self._pending_inputs.add(call_id)
                        else:
                            self._open_tools.add(call_id)
                    elif etype == "tool.execution_complete" and isinstance(call_id, str) and call_id:
                        self._open_tools.discard(call_id)
                        self._pending_inputs.discard(call_id)
                    elif etype == "permission.requested":
                        self._pending_permissions.add(str(req_id or ev.get("id") or "permission"))
                    elif etype == "permission.completed" and req_id:
                        self._pending_permissions.discard(str(req_id))
                    elif etype in _INPUT_REQUESTED_TYPES and not subagent:
                        self._pending_inputs.add(str(req_id or call_id or ev.get("id") or "input"))
                    elif etype in _INPUT_COMPLETED_TYPES and not subagent:
                        for key in (req_id, call_id):
                            if key:
                                self._pending_inputs.discard(str(key))
                    elif etype in _INPUT_CLEARED_TYPES and not subagent:
                        if etype == "session.shutdown":
                            self._reset()
                            continue
                        self._pending_inputs.clear()
                        if etype in {"assistant.idle", "session.idle"}:
                            self._pending_permissions.clear()
                    if etype in _BUSY_EVENT_TYPES or etype in _SETTLED_EVENT_TYPES:
                        if not subagent:
                            self._busy = etype in _BUSY_EVENT_TYPES
                self._offset = handle.tell()
        except OSError:
            return None
        if not self._saw_any:
            return None
        if self._open_subagents:
            return "active background sub-agent in transcript"
        if self._pending_permissions or self._pending_inputs:
            return "unanswered permission or user input in transcript"
        if self._open_tools:
            return "in-flight tool call in transcript"
        if self._busy:
            return "active turn in transcript"
        return None


def transcript_busy_reason(session_id: str, *, state_dir: Path | None = None) -> str | None:
    """Corroborate busyness by streaming Copilot's local transcript (never proves idle alone)."""
    root = state_dir if state_dir is not None else sessions._session_state_dir()
    return _TranscriptFold(root / session_id / "events.jsonl").refresh()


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


def _copilot_still_alive(pid: int, start_time: str) -> bool:
    observed = locks.process_start_time(pid)
    if observed == start_time:
        return True
    if observed is not None:
        # Distinct birth token proves the original PID exited and was reused.
        return False
    # Unavailable birth token may indicate a failed query rather than exit: fail closed.
    return bool(locks.pid_alive(pid))


def _finalize_lock_for_record(record: tracking.WorktreeRecord) -> Any | None:
    """Resolve the owning worktree repository's ``FinalizeLock``, or ``None`` if unavailable."""
    from . import finalize

    try:
        config = cfg.load_config(project=record.repo) if record.repo else cfg.load_config()
        repo = tracking._repo_for_record(config, record)
        if repo is not None and getattr(repo, "worktree_root", None):
            return finalize.FinalizeLock(
                Path(repo.worktree_root) / ".finalize.lock",
                timeout=10,
                stale_after=3600,
            )
    except Exception:
        return None
    return None


def _snapshot_restore_state(
    worktree_id: str, project: str | None,
) -> tuple[bytes | None, dict[str, Any] | None]:
    """Capture prior stop marker bytes and last-live snapshot before persisting Stop intent."""
    effective_project = project or cfg.project_name()
    stop_path = psmux_restore_store._stop_marker_path(effective_project, worktree_id)
    prior_stop: bytes | None = None
    try:
        prior_stop = stop_path.read_bytes()
    except OSError:
        prior_stop = None
    prior_live = psmux_restore_store.load_last_live(worktree_id, project=effective_project)
    return prior_stop, prior_live


def _read_stop_marker_bytes(worktree_id: str, project: str | None) -> bytes | None:
    effective_project = project or cfg.project_name()
    stop_path = psmux_restore_store._stop_marker_path(effective_project, worktree_id)
    try:
        return stop_path.read_bytes()
    except OSError:
        return None


def _restore_prior_stop_state(
    worktree_id: str,
    project: str | None,
    *,
    prior_stop: bytes | None,
    written_stop: bytes | None,
    prior_live: dict[str, Any] | None,
) -> None:
    """Conditionally roll back our Stop marker and restore last-live snapshot on pre-signal refusal."""
    import os
    import tempfile

    effective_project = project or cfg.project_name()
    stop_path = psmux_restore_store._stop_marker_path(effective_project, worktree_id)
    try:
        stop_path.parent.mkdir(parents=True, exist_ok=True)
        with tracking._RecordLock(stop_path, require_sidecar=True):
            try:
                current = stop_path.read_bytes()
            except OSError:
                current = None
            # Only undo if the file still matches the exact marker this call wrote.
            if written_stop is None or current != written_stop:
                return
            if prior_stop is None:
                stop_path.unlink(missing_ok=True)
            else:
                fd, tmp = tempfile.mkstemp(prefix=".stop-restore-", suffix=".tmp", dir=str(stop_path.parent))
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(prior_stop)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(tmp, stop_path)
                finally:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
        if prior_live is not None:
            psmux_restore_store.save_last_live(prior_live)
    except Exception:
        pass


def end_exact_cli_session(
    worktree_id: str,
    session_id: str,
    *,
    dry_run: bool = False,
    force: bool = False,
    settle_timeout: float = 6.0,
    mux: str | None = None,
) -> dict[str, Any]:
    """Retire one exact detached local CLI/mux session while preserving workspace and history.

    ``force`` switches retirement from graceful double/triple Ctrl-C to hard
    pinned-pane kill ONLY after every identity, custody, attachment, topology,
    and busyness check has passed. ``force`` never bypasses identity, custody,
    or live-use protection.
    """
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
) -> dict[str, Any]:
    if not yaml_path.is_file():
        return _fail(
            "native_end_owner_unsupported",
            f"Worktree {worktree_id} record no longer exists",
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=dry_run,
        )
    try:
        rec = tracking.load_record(yaml_path)
    except (OSError, ValueError) as exc:
        return _fail(
            "native_end_owner_unavailable",
            f"Worktree record unreadable: {exc}",
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=dry_run,
        )

    # Custody checks (NEVER bypassed by force).
    if rec.kind == "system":
        return _fail(
            "native_end_custody_held",
            "Daemon-owned system worktree sessions cannot be ended via CLI/mux end",
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=dry_run,
        )
    if rec.kind == "bridge":
        return _fail(
            "native_end_owner_unsupported",
            "Bridge-managed ACP worktrees must be ended via managed exact end",
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=dry_run,
        )
    if rec.pending_handoffs:
        return _fail(
            "native_end_custody_held",
            f"Worktree {worktree_id} has a pending handoff cutover",
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=dry_run,
        )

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

    # Worktree head / successor guard (NEVER bypassed by force).
    head_sid = rec.resolved_head_session
    if head_sid and head_sid != session_id:
        head_entry = rec.session_entry(head_sid)
        if head_entry is None or (not head_entry.ended_at and head_entry.state == "active"):
            return _fail(
                "expected_native_mismatch",
                f"Worktree {worktree_id} head belongs to successor session {head_sid}",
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
            bound = reclaim.resolve_bound_copilots(
                worktree_id=worktree_id,
                worktree_path=rec.worktree_path,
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
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=dry_run,
            )
        # Confirmed absent: never write a Stop marker or stamp; dry-run previews no-op.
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
        named = sessions._mux_named_session_target(mux_name, mux_bin)
        return {
            "already_exited": False,
            "pane_id": sole["pane_id"],
            "pinned_target": f"{named}:{sole['window_pane']}",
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

    # Owning-boundary transcript busyness corroboration (NEVER bypassed by force).
    transcript_fold = _TranscriptFold(sessions._session_state_dir() / session_id / "events.jsonl")
    busy_reason = transcript_fold.refresh()
    if busy_reason is not None:
        return _fail(
            "native_end_busy",
            f"Session {session_id} is busy ({busy_reason})",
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
    # Snapshot prior recovery state so pre-signal refusal leaves restoration state unchanged.
    prior_stop, prior_live = _snapshot_restore_state(worktree_id, active_project)
    try:
        psmux_restore_store.record_explicit_stop(
            worktree_id,
            project=active_project,
            head_session_id=session_id,
            strict=True,
        )
    except Exception as exc:
        return _fail(
            "native_end_unconfirmed",
            f"Could not persist generation-scoped stop intent: {exc}",
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=False,
        )
    written_stop = _read_stop_marker_bytes(worktree_id, active_project)

    # Revalidate live target AND obligations AFTER record_explicit_stop (lock/fsync window)
    # before signaling; roll back Stop intent on any pre-signal refusal.
    post_stop_pin, post_stop_err = _verify_live_pin(
        expected_pid=copilot_pid,
        expected_start=copilot_start,
        expected_pane_id=pane_id,
        expected_incarnation=incarnation,
    )
    if post_stop_err is not None:
        _restore_prior_stop_state(
            worktree_id,
            active_project,
            prior_stop=prior_stop,
            written_stop=written_stop,
            prior_live=prior_live,
        )
        return post_stop_err
    if not (post_stop_pin is not None and post_stop_pin.get("already_exited")):
        post_busy = transcript_fold.refresh()
        if post_busy is not None:
            _restore_prior_stop_state(
                worktree_id,
                active_project,
                prior_stop=prior_stop,
                written_stop=written_stop,
                prior_live=prior_live,
            )
            return _fail(
                "native_end_busy",
                f"Session {session_id} became busy before signaling ({post_busy})",
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=False,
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
            if not _mux_send_keys_pinned(pinned_target, mux_bin, "C-c"):
                gone = _confirmed_gone()
            else:
                time.sleep(0.5)
                native_exited, settle_err = _check_settling_original_pane()
                if settle_err is not None:
                    return settle_err
                if native_exited:
                    gone = _wait_gone(settle_timeout)
                else:
                    recheck, re_err = _verify_live_pin(
                        expected_pid=copilot_pid,
                        expected_start=copilot_start,
                        expected_pane_id=pane_id,
                        expected_incarnation=incarnation,
                    )
                    if re_err is not None:
                        return re_err
                    if recheck is not None and recheck.get("already_exited"):
                        gone = _wait_gone(1.0)
                    else:
                        assert recheck is not None
                        pinned_target = str(recheck["pinned_target"])
                        _mux_send_keys_pinned(pinned_target, mux_bin, "C-c")
                        first_window = min(1.5, settle_timeout)
                        gone = _wait_gone(first_window)
                        if not gone:
                            native_exited2, settle_err2 = _check_settling_original_pane()
                            if settle_err2 is not None:
                                return settle_err2
                            if native_exited2:
                                gone = _wait_gone(max(settle_timeout - first_window, 0.0))
                            else:
                                recheck2, re_err2 = _verify_live_pin(
                                    expected_pid=copilot_pid,
                                    expected_start=copilot_start,
                                    expected_pane_id=pane_id,
                                    expected_incarnation=incarnation,
                                )
                                if re_err2 is not None:
                                    return re_err2
                                if recheck2 is not None and recheck2.get("already_exited"):
                                    gone = _wait_gone(1.0)
                                else:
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
    p.add_argument("--settle-timeout", type=float, default=6.0, help="Seconds to wait for graceful Ctrl-C quit (default: 6.0)")
    p.add_argument("--json", action="store_true", help="Emit a single JSON result object")


add_parser = add_parsers


def cmd_end_session(args: argparse.Namespace) -> int:
    payload = end_exact_cli_session(
        args.worktree_id,
        args.session_id,
        dry_run=bool(getattr(args, "dry_run", False)),
        force=bool(getattr(args, "force", False)),
        settle_timeout=float(getattr(args, "settle_timeout", 6.0)),
    )
    if getattr(args, "json", False):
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
