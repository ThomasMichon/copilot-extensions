"""Copilot CLI session-state scanning.

Scans ~/.copilot/session-state/ to detect active Copilot sessions
(by lock file + process check) and extract latest session summaries
for worktree annotation.

Session discovery is **registry-driven** (random access by exact session id).
The only sanctioned full walk of the state root is the explicit
``backfill_sessions()`` repair -- see ``docs/patterns/session-state-access.md``.
"""

from __future__ import annotations

from typing import Any
from collections.abc import Callable, Iterable
import json
import logging
import os
import platform
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import activity, tracking
from agent_remote_driver import mux_creation
from agent_remote_driver.mux_creation import is_psmux as _is_psmux
from .sessions_pane_args import (
    cleanup_mux_pane_args as cleanup_mux_pane_args,
    file_mux_pane_cmd as file_mux_pane_cmd,
    prompt_controls as prompt_controls,
)
from .sessions_pane_retire import (
    _mux_bin as _mux_bin,
    _mux_last_window_guard as _mux_last_window_guard,  # noqa: F401 -- re-export for tests
    _mux_pane_alive as _mux_pane_alive,
    _mux_pane_process_tree as _mux_pane_process_tree,
    _retire_failed_successor as _retire_failed_successor,
    mux_retire_pane as mux_retire_pane,  # noqa: F401 -- re-export for callers (e.g. pane_reaper, __main__)
)

_YamlSafeLoader: Any = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


@dataclass
class SessionContext:
    """Aggregated session info for a set of worktree paths."""

    active_sessions: dict[str, list[str]] = field(default_factory=dict)
    """normalized_path → list of session_ids with live Copilot processes"""

    unavailable_paths: set[str] = field(default_factory=set)
    """Worktrees with registered sessions whose ownership could not be observed."""
    unavailable_reasons: dict[str, list[str]] = field(default_factory=dict)

    stale_locks: dict[str, list[int]] = field(default_factory=dict)
    """normalized_path → pids from ``inuse.<pid>.lock`` files whose process is
    NOT a live Copilot (a crashed/killed session that never cleaned up its
    lock). Distinct from ``active_sessions`` (a LIVE bound process): this is the
    residue the Picker's Reclaim verb must clear "to the point where the pid
    lock file is removed". A worktree with a stale lock but no mux/live-lock is
    still offered Reclaim (file-only cleanup), never stranded ACTIVE."""

    latest_summary: dict[str, str] = field(default_factory=dict)
    """normalized_path → best available session display text (summary or name)"""

    session_count: dict[str, int] = field(default_factory=dict)
    """normalized_path → total number of Copilot sessions found"""

    turn_count: dict[str, int] = field(default_factory=dict)
    """normalized_path → total user-message turns across all sessions"""

    last_activity: dict[str, str] = field(default_factory=dict)
    """normalized_path → ISO updated_at of the most-recent session"""

    last_message_at: dict[str, str] = field(default_factory=dict)
    """normalized_path → latest real root user/assistant message instant."""

    context_pct: dict[str, int] = field(default_factory=dict)
    """normalized_path → context-window utilization % of the most-recent session"""

    live_intent: dict[str, str] = field(default_factory=dict)
    """normalized_path → most-recent session's live agent intent (the pulse).

    Passively derived from the ``assistant.intent`` stream by the agent-worktrees
    live-pulse extension (sidecar ``substatus.json``); never the agent-asserted
    disposition.  The picker renders this as a dim, expiring line and NEVER
    treats it as the durable ``follow_up`` flag.
    """

    live_intent_at: dict[str, str] = field(default_factory=dict)
    """normalized_path → ISO timestamp the live intent was last updated."""

    live_intent_idle: dict[str, bool] = field(default_factory=dict)
    """normalized_path → whether the pulse's session had gone idle at flush."""

    live_rest: dict[str, str] = field(default_factory=dict)
    """normalized_path → the graded REST state (copilot-extensions#228): one of
    ``"busy"`` / ``"idle"`` / ``"awaiting-operator"``.

    Sourced two ways: the crisp value comes from the live-pulse extension's
    ``substatus.json`` sidecar (``busy`` = a turn is running; ``idle`` = done-rest,
    the session went quiescent; ``awaiting-operator`` = parked on a human
    input/permission request, "this needs me"); when the sidecar is absent the
    **backbone** fills a COARSE ``busy`` / ``idle`` from a bounded ``events.jsonl``
    tail (turn boundaries). So ``live_rest`` may be present with **no extension
    loaded** — do NOT infer "extension loaded" from its presence. Only
    ``awaiting-operator`` is extension-only (``session.idle`` and the
    ``*.requested`` prompts are ephemeral and never persist to disk). Enrichment
    only, never the durable ``follow_up`` disposition."""

    live_rest_at: dict[str, str] = field(default_factory=dict)
    """normalized_path → ISO timestamp of the last rest-state transition."""

    _latest_ts: dict[str, str] = field(default_factory=dict)
    """Internal: tracks latest updated_at per path for summary selection."""

    _activity_ts: dict[str, str] = field(default_factory=dict)
    """Internal: tracks latest updated_at per path for activity/context selection."""

    last_session_id: dict[str, str] = field(default_factory=dict)
    """normalized_path → session_id of the most-recent session carrying
    conversation data (``session.db``/``events.jsonl``).

    Folded into the single ``scan_sessions``/``_enrich_session_dir`` pass so the
    list command no longer re-scans **all** of ``session-state`` once per
    worktree -- that per-worktree full scan was O(worktrees x sessions)
    ``yaml.safe_load`` calls and could pin a CPU core on a large tree (GH #198).
    This is transcript metadata only, never the current-session authority:
    callers derive resumability from ``WorktreeRecord.resolved_head_session``.
    Detached sessions are skipped, conversation data is required, and newest
    ``updated_at`` wins."""

    _last_sid_ts: dict[str, str] = field(default_factory=dict)
    """Internal: tracks latest updated_at per path for last_session_id selection.
    Independent of ``_activity_ts`` so an older *valid* session still wins over a
    newer stale stub (which ``last_activity`` may reflect but a resume target
    must not)."""


def _normalize_path(p: str) -> str:
    """Normalize a path for comparison -- strip trailing separators."""
    return p.rstrip("/\\")


from .session_dir_cache import (  # noqa: E402
    _REST_TAIL_WINDOW as _REST_TAIL_WINDOW,
    _infer_rest_from_events,
    _read_context_pct,
    _read_substatus,
)


def _update_activity(
    ctx: SessionContext,
    norm_path: str,
    entry: Path,
    updated_at: str,
    *,
    listing: Any = None,
) -> None:
    """Track the most-recent session's activity timestamp + context %.

    ``last_activity`` and ``context_pct`` always reflect the newest
    session (by ``updated_at``) for a worktree, independent of whether
    that session has a usable title.
    """
    if not updated_at:
        return
    # GH #198: track the newest session that carries conversation data as the
    # worktree's resume target (``last_session_id``), *before* the
    # last_activity gate below. This tracker is independent so an older valid
    # session still wins over a newer stale stub -- mirroring
    # ``find_latest_session_id`` (which skips stubs lacking session.db /
    # events.jsonl). Detached sessions are already skipped by every caller.
    has_conversation = (
        (listing.has_session_db or listing.has_events)
        if listing is not None
        else ((entry / "session.db").exists() or (entry / "events.jsonl").exists())
    )
    if has_conversation:
        sid_prev = ctx._last_sid_ts.get(norm_path, "")
        if not sid_prev or updated_at > sid_prev:
            ctx._last_sid_ts[norm_path] = updated_at
            ctx.last_session_id[norm_path] = entry.name
    prev = ctx._activity_ts.get(norm_path, "")
    if prev and updated_at <= prev:
        return
    ctx._activity_ts[norm_path] = updated_at
    ctx.last_activity[norm_path] = updated_at
    pct = (
        None if listing is not None and not listing.has_context
        else _read_context_pct(entry)
    )
    if pct is not None:
        ctx.context_pct[norm_path] = pct
    elif norm_path in ctx.context_pct:
        # Newest session has no context.json -- drop a stale older value
        # rather than misreport an unrelated session's utilization.
        del ctx.context_pct[norm_path]
    # The live pulse follows the same newest-session-wins rule as context %: a
    # newer session without a sidecar clears any stale intent from an older one.
    sub = (
        None if listing is not None and not listing.has_substatus
        else _read_substatus(entry)
    )
    rest: str | None = None
    rest_at = ""
    if sub is not None:
        intent, sub_at, idle, rest, rest_at = sub
        ctx.live_intent[norm_path] = intent
        ctx.live_intent_at[norm_path] = sub_at
        ctx.live_intent_idle[norm_path] = idle
    else:
        ctx.live_intent.pop(norm_path, None)
        ctx.live_intent_at.pop(norm_path, None)
        ctx.live_intent_idle.pop(norm_path, None)
    # REST (copilot-extensions#228): prefer the crisp sidecar value written by the
    # live-pulse extension; when it is absent (extension not loaded, or a legacy
    # sidecar without a graded rest) fall back to a COARSE busy/idle inferred from
    # a BOUNDED events.jsonl tail -- the non-load-bearing backbone. ``restAt`` is
    # only a real ISO timestamp from the sidecar; the coarse backbone carries none.
    if rest is None and (listing is None or listing.has_events):
        rest = _infer_rest_from_events(entry)
        rest_at = ""
    if rest is not None:
        ctx.live_rest[norm_path] = rest
        if rest_at:
            ctx.live_rest_at[norm_path] = rest_at
        else:
            ctx.live_rest_at.pop(norm_path, None)
    else:
        ctx.live_rest.pop(norm_path, None)
        ctx.live_rest_at.pop(norm_path, None)


def _session_state_dir() -> Path:
    """Return the Copilot session-state directory."""
    from . import config as cfg

    return cfg.copilot_home() / "session-state"


# Marker file Copilot CLI writes into a session-state directory when the
# session is a *detached child of a spawning parent* -- i.e. its
# ``detachedFromSpawningParentSessionId`` is set. Per the CLI's own schema,
# this is "a detached headless rem-agent run launched on the parent's
# interactive shutdown" (the subconscious / memory-consolidation pass).
#
# Such a session inherits the parent session's ``cwd`` -- which, when an
# *old* session is consolidated, is an already-finalized worktree path. The
# CLI is not worktree-aware and reuses that cwd, so without this guard the
# detached run's live ``copilot`` process makes a finalized worktree look
# active again (blocking cleanup) and pollutes its display summary. These
# background continuation runs must never be attributed to a worktree.
_DETACHED_MARKER = ".detached"


def _is_detached_session(entry: Path) -> bool:
    """Whether *entry* is a detached parent-continuation session dir.

    Detected via the ``.detached`` marker file the Copilot CLI writes for
    sessions whose context continues a spawning parent (e.g. a headless
    rem-agent / subconscious consolidation run). Such sessions reuse the
    parent's cwd and must be excluded from worktree liveness/attribution.
    Never raises -- treats any error as "not detached".
    """
    try:
        return (entry / _DETACHED_MARKER).exists()
    except OSError:
        return False


_default_is_detached_session = _is_detached_session


def _is_process_alive(pid: int) -> bool:
    """Check if a process is running."""
    if platform.system() == "Windows":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = getattr(ctypes, "windll").kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if handle:
            getattr(ctypes, "windll").kernel32.CloseHandle(handle)
            return True
        return False
    else:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


# Cached kernel32 handle for Windows process queries (avoids per-call DLL setup)
_kernel32 = None


def _get_kernel32() -> Any:
    """Return a configured kernel32 WinDLL handle, cached after first call."""
    global _kernel32
    if _kernel32 is not None:
        return _kernel32
    import ctypes
    from ctypes import wintypes

    k32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD,
        wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    _kernel32 = k32
    return k32


def _is_copilot_process(
    pid: int,
    *,
    lock_path: Path | None = None,
    expected_birth: str | int | None = None,
) -> bool:
    """Check if a PID belongs to a matching Copilot CLI process."""
    if platform.system() in {"Darwin", "Windows"}:
        from . import session_liveness

        return session_liveness.lock_pid_state(
            pid, lock_path=lock_path, expected_birth=expected_birth,
        ) is True
    cmdline_path = Path(f"/proc/{pid}/cmdline")
    try:
        content = cmdline_path.read_bytes()
        return b"copilot" in content
    except OSError:
        return False


_default_is_copilot_process = _is_copilot_process


def _call_is_copilot_process(pid: int, *, lock_path: Path | None = None) -> bool:
    """Call ``_is_copilot_process`` with ``lock_path`` while preserving 1-arg test patches."""
    if _is_copilot_process is _default_is_copilot_process:
        return _is_copilot_process(pid, lock_path=lock_path)
    return _is_copilot_process(pid)


# picker-cache-first-paint (dotfiles#948): the per-session turn-count sidecar.
# ``events.jsonl`` is append-only and can reach tens of MB, so re-counting
# ``"user.message"`` lines across every session on each populate/refresh is the
# dominant scan cost (measured: ~2s over 476 MB on cloud1). This memoizes the
# count keyed by file size next to the events file, so a stable session costs a
# stat + tiny JSON read, and a grown session re-reads ONLY the appended bytes.
_TURNS_SIDECAR = ".aw-turns.json"


def _count_user_turns(entry: Path) -> int:
    """User-turn count for a session dir, computed incrementally.

    Counts ``"user.message"`` lines in ``events.jsonl`` but reuses a size-keyed
    sidecar (``.aw-turns.json``) so an unchanged file is O(1) and a grown file
    only re-reads the appended tail (events.jsonl is append-only, line-delimited,
    so the cached size is a line boundary). Falls back to a full recount when the
    file shrank/rotated or the sidecar is unreadable. Best-effort: a read/write
    hiccup never raises (returns the best count it has).
    """
    from .sessions_messages import read

    return read(entry)[0]


def _session_entry_lock_state(
    state_dir: Path, session_id: str, worktree_path: str | None = None, *, strict_cwd: bool = False,
) -> tuple[int | None, list[int]]:
    """Return matching-CWD live and stale lock PIDs; strict CWD failures raise."""
    from .push_timeout import ObservationUnavailable

    if strict_cwd:
        from .session_projection import _valid_session_id

        if not _valid_session_id(session_id):
            raise ObservationUnavailable("Invalid registered session identity")
    sdir = state_dir / session_id
    if not strict_cwd and not sdir.is_dir():
        return None, []
    # Detached parent-continuation runs reuse a foreign cwd -- never a live
    # signal for THIS worktree (mirrors _enrich_session_dir).
    if _is_detached_session(sdir):
        return None, []
    try:
        if strict_cwd:
            with os.scandir(sdir) as entries:
                lock_files = [Path(entry.path) for entry in entries
                              if entry.name.startswith("inuse.") and entry.name.endswith(".lock")]
        else:
            lock_files = list(sdir.glob("inuse.*.lock"))
    except FileNotFoundError:
        return None, []
    except OSError as error:
        if strict_cwd:
            raise ObservationUnavailable("Registered session locks could not be observed") from error
        return None, []
    stale_pids: list[int] = []
    for lock_file in lock_files:
        parts = lock_file.stem.split(".")
        if len(parts) < 2 or (strict_cwd and len(parts) != 2):
            if strict_cwd:
                raise ObservationUnavailable("Registered session has an unrecognized lock")
            continue
        try:
            pid = int(parts[1])
        except ValueError:
            if strict_cwd:
                raise ObservationUnavailable("Registered session has an unrecognized lock")
            continue
        if strict_cwd and pid <= 0:
            raise ObservationUnavailable("Registered session has an unrecognized lock")
        if strict_cwd and _is_copilot_process is _default_is_copilot_process:
            from . import session_liveness

            try:
                state = session_liveness.lock_pid_state(pid, lock_path=lock_file)
            except Exception as error:
                raise ObservationUnavailable("Registered session process observation is unavailable") from error
            if state is None:
                raise ObservationUnavailable("Registered session process observation is unavailable")
            live = state
        else:
            live = _call_is_copilot_process(pid, lock_path=lock_file)
            if strict_cwd and not live:
                from . import session_liveness

                try:
                    state = session_liveness.lock_pid_state(pid, lock_path=lock_file)
                except Exception as error:
                    raise ObservationUnavailable("Registered session process observation is unavailable") from error
                if state is None:
                    raise ObservationUnavailable("Registered session process observation is unavailable")
                live = state
        if live:
            if worktree_path is not None:
                from . import reclaim

                cwd = reclaim._session_cwd(sdir)
                if strict_cwd and (not cwd or not worktree_path):
                    raise ObservationUnavailable("Registered session working directory is unavailable")
                if not reclaim._cwd_under(cwd, worktree_path):
                    return None, stale_pids
            return pid, stale_pids
        stale_pids.append(pid)
    return None, stale_pids


_default_session_entry_lock_state = _session_entry_lock_state


def worktree_session_lock_state(rec: tracking.WorktreeRecord, *, strict: bool = False) -> tuple[bool, list[int]]:
    """Read registered PID locks and CWDs without conversation/process sweeps.
    Only live matching-CWD Copilots count; other PIDs are stale lock residue.
    Best-effort: an unindexed worktree returns ``(False, [])``.
    Explicit registry repair supplies missing session identities.
    """
    from .push_timeout import ObservationUnavailable

    sessions_list = getattr(rec, "sessions", None)
    if not sessions_list:
        return False, []
    state_dir = _session_state_dir()
    if not state_dir.exists():
        return False, []
    stale_pids: list[int] = []
    unavailable = False
    for entry in sessions_list:
        sid = getattr(entry, "session_id", None)
        if not sid:
            continue
        try:
            pid, stale = _session_entry_lock_state(
                state_dir, sid, getattr(rec, "worktree_path", "") or "", strict_cwd=strict,
            )
        except ObservationUnavailable:
            unavailable = True
            continue
        if pid is not None:
            return True, stale_pids
        stale_pids.extend(stale)
    if unavailable:
        raise ObservationUnavailable("Registered session working directory is unavailable")
    return False, stale_pids


def session_id_is_live(rec: tracking.WorktreeRecord, session_id: str) -> bool:
    """Check one registered session; unavailable live-session CWD raises."""
    sessions_list = getattr(rec, "sessions", None)
    if not sessions_list or not any(
        getattr(entry, "session_id", None) == session_id for entry in sessions_list
    ):
        return False
    state_dir = _session_state_dir()
    if not state_dir.exists():
        return False
    pid, _stale = _session_entry_lock_state(
        state_dir, session_id, getattr(rec, "worktree_path", "") or "", strict_cwd=True,
    )
    return pid is not None


def worktree_has_live_session(rec: tracking.WorktreeRecord) -> bool:
    """Cheap ACTIVE check for the picker's cache-only first paint."""
    return worktree_session_lock_state(rec)[0]


def _enrich_session_dir(
    session_dir: Path,
    session_id: str,
    worktree_path: str,
    ctx: SessionContext,
) -> None:
    """Read a single session directory and populate ctx fields.

    Shared helper for fast-path scanning -- reads workspace.yaml for
    summary, events.jsonl for turn count, and lock files for liveness.
    """
    from . import cleanup_liveness, reclaim, session_dir_cache, sessions_messages
    from .push_timeout import ObservationUnavailable
    from .session_projection import _valid_session_id

    norm_path = _normalize_path(worktree_path)
    if not _valid_session_id(session_id):
        cleanup_liveness.record_unavailable(ctx, norm_path, "Invalid registered session identity")
        return
    entry = session_dir / session_id
    try:
        listing = session_dir_cache.scan_session_dir(entry)
    except OSError:
        cleanup_liveness.record_unavailable(ctx, norm_path, "Registered session directory could not be observed")
        return
    if listing is None:
        return

    # Skip detached parent-continuation sessions (e.g. headless rem-agent /
    # subconscious runs); they reuse the parent's cwd and must not be
    # attributed to this worktree.
    detached = (
        listing.detached
        if _is_detached_session is _default_is_detached_session
        else _is_detached_session(entry)
    )
    if detached:
        return

    ws = (
        session_dir_cache.read_workspace_metadata(
            entry / "workspace.yaml", stat_result=listing.workspace_stat,
        )
        if listing.has_workspace
        else None
    )

    # Turn count and message activity share the same incremental metadata read.
    if listing.has_events or listing.has_substatus:
        turns, message_at = session_dir_cache.read_messages_cached(
            entry,
            sessions_messages.read_checked,
            events_stat=listing.events_stat,
            substatus_stat=listing.substatus_stat,
            sidecar_stat=listing.sidecar_stat,
            stats_known=True,
        )
        if turns > 0:
            ctx.turn_count[norm_path] = ctx.turn_count.get(norm_path, 0) + turns
        latest = sessions_messages.newest(ctx.last_message_at.get(norm_path), message_at)
        if latest:
            ctx.last_message_at[norm_path] = latest

    # Summary and activity from workspace.yaml
    if ws is not None and ws.has_mapping:
        _update_activity(ctx, norm_path, entry, ws.updated_at, listing=listing)
        if ws.display_text:
            prev_ts = ctx._latest_ts.get(norm_path, "")
            if not prev_ts or ws.updated_at > prev_ts:
                ctx._latest_ts[norm_path] = ws.updated_at
                ctx.latest_summary[norm_path] = ws.display_text

    # Session count
    ctx.session_count[norm_path] = ctx.session_count.get(norm_path, 0) + 1

    if not listing.lock_files and _session_entry_lock_state is _default_session_entry_lock_state:
        return

    cwd = (
        (ws.cwd if ws is not None else "")
        if reclaim._session_cwd is reclaim._read_session_cwd
        else reclaim._session_cwd(entry)
    )
    cwd_matches = reclaim._cwd_under(cwd, worktree_path)
    try:
        pid, stale = _session_entry_lock_state(session_dir, session_id, worktree_path, strict_cwd=True)
    except ObservationUnavailable as exc:
        cleanup_liveness.record_unavailable(ctx, norm_path, str(exc) or "Registered session liveness observation is unavailable")
        return
    if pid is not None:
        ctx.active_sessions.setdefault(norm_path, []).append(session_id)
    elif cwd_matches and stale:
        ctx.stale_locks.setdefault(norm_path, []).extend(stale)


def scan_sessions_fast(
    records: list[tracking.WorktreeRecord],
    *,
    deadline: Any = None,
) -> SessionContext:
    """Targeted session scan using the per-worktree session registry."""
    ctx = SessionContext()
    session_dir = _session_state_dir()
    if not session_dir.exists():
        return ctx

    for index, rec in enumerate(records):
        if deadline is not None and deadline.expired():
            for rem_rec in records[index:]:
                if rem_rec.worktree_path:
                    ctx.unavailable_paths.add(_normalize_path(rem_rec.worktree_path))
            return ctx
        if not rec.worktree_path:
            continue
        rec_sessions = getattr(rec, "sessions", None)
        if not rec_sessions:
            continue
        for entry in rec_sessions:
            if deadline is not None and deadline.expired():
                for rem_rec in records[index:]:
                    if rem_rec.worktree_path:
                        ctx.unavailable_paths.add(_normalize_path(rem_rec.worktree_path))
                return ctx
            _enrich_session_dir(session_dir, entry.session_id, rec.worktree_path, ctx)
            if deadline is not None and deadline.expired():
                for rem_rec in records[index:]:
                    if rem_rec.worktree_path:
                        ctx.unavailable_paths.add(_normalize_path(rem_rec.worktree_path))
                return ctx

    return ctx


def validate_session_id(session_id: str | None) -> str | None:
    """Return *session_id* iff its state dir exists and carries conversation
    data (``session.db`` or ``events.jsonl``), else ``None``.

    Used by the resume path to validate a ``parent_session`` fallback (#1029)
    before handing it to ``copilot --resume`` -- a stale/pruned pointer must not
    produce an "unknown session" launch.
    """
    if not session_id:
        return None
    if "/" in session_id or "\\" in session_id or ".." in session_id:
        return None
    sdir = _session_state_dir() / session_id
    if not sdir.is_dir():
        return None
    if not (sdir / "session.db").exists() and not (sdir / "events.jsonl").exists():
        return None
    return session_id


def find_latest_session_id_fast(
    worktree_path: str,
    sessions: list[tracking.SessionEntry] | None,
) -> str | None:
    """Find the most recent Copilot session ID using the registry.

    If *sessions* is None (pre-registry) or empty (registry active but
    no sessions recorded -- e.g. hook failed to fire), returns ``None``:
    per the invariant (GH #198) a launch/auto-resume lookup must not sweep all
    of session-state to recover a target. An explicit backfill
    (``agent-worktrees backfill-sessions`` / ``doctor``) repairs the registry.

    Validates each candidate: session dir must exist and contain
    ``session.db`` or ``events.jsonl`` (not a stale stub).
    """
    if not sessions:
        # Invariant (GH #198): random-access only. With no registry there is no
        # target to random-access, and a routine launch/auto-resume is not
        # severe enough to justify a full session-state sweep -- return None.
        # Callers degrade gracefully (no auto-resume); an explicit backfill
        # repairs the registry off the hot path.
        return None

    session_dir = _session_state_dir()
    if not session_dir.exists():
        return None

    best_id: str | None = None
    best_ts: str = ""

    for entry in sessions:
        sid = entry.session_id
        sdir = session_dir / sid
        if not sdir.is_dir():
            continue
        # Must have conversation data
        if not (sdir / "session.db").exists() and not (sdir / "events.jsonl").exists():
            continue
        # Use workspace.yaml updated_at for ordering
        ws_file = sdir / "workspace.yaml"
        if ws_file.exists():
            try:
                with open(ws_file, encoding="utf-8") as f:
                    ws_data = yaml.load(f, Loader=_YamlSafeLoader)
                updated_at = str(ws_data.get("updated_at", "")) if ws_data else ""
            except Exception:
                updated_at = ""
        else:
            updated_at = entry.started_at or ""

        if updated_at > best_ts:
            best_ts = updated_at
            best_id = sid

    return best_id


def session_has_conversation_data(session_id: str | None) -> bool:
    """True when *session_id*'s on-disk dir exists AND holds real conversation
    data (``session.db`` or ``events.jsonl``).

    This is the same validity bar ``find_latest_session_id*`` apply: a session
    directory with only a ``workspace.yaml`` is a stale stub that Copilot CLI
    rejects with "No session matched", so ``--resume``-ing it would silently
    cold-start. Callers use this to reject a stub *before* handing an id to
    ``--resume`` / a ``/resume`` hint.
    """
    if not session_id:
        return False
    sdir = _session_state_dir() / session_id
    if not sdir.is_dir():
        return False
    return (sdir / "session.db").exists() or (sdir / "events.jsonl").exists()


def resolve_resume_target(
    record: tracking.WorktreeRecord, *,
    conversation_data: Callable[[str], bool] | None = None,
    latest_session: Callable[[str, list[tracking.WorktreeRecord] | None], str | None] | None = None,
) -> str | None:
    """The concrete session id a resume should reattach to -- freshest first.

    The single execution-time answer to "which session does this worktree
    resume?", used by the launch executor for Open / Resume / Bare resume so
    all three agree on one target:

      1. the record's **asserted lifecycle head** (``resolved_head_session``)
         -- the authoritative "current session" a handoff/cutover may have
         advanced -- or, with none, a **yielded head** (a handoff no successor
         linked here; the same one the worktree listing shows), whichever
         still has on-disk conversation data; then
      2. the **filesystem-latest** valid session
         (``find_latest_session_id_fast``) for un-annotated records; else
      3. ``None`` -- nothing resumable exists (a genuine cold start).

    Preferring the head over pure mtime is what lets Bare resume always surface
    a ``/resume`` id, and stops an "Open"/"Resume" of a worktree whose newest
    on-disk dir is a stub from blank-starting when a valid head still exists.
    Never raises: any lookup hiccup degrades to the fast-latest path.
    """
    try:
        head = getattr(record, "resolved_head_session", None)
        if not head:
            from .tracking_lifecycle import yielded_head_session

            head = yielded_head_session(record)
    except Exception:
        head = None
    has_data = conversation_data if conversation_data is not None else session_has_conversation_data
    latest = latest_session if latest_session is not None else find_latest_session_id_fast
    if head and has_data(head):
        return head
    return latest(
        getattr(record, "worktree_path", ""), getattr(record, "sessions", None),
    )


def backfill_sessions(records: list[tracking.WorktreeRecord], *, strict: bool = False) -> dict[str, list[str]]:
    """Populate empty session registries from existing session-state data.

    Scans ``~/.copilot/session-state/`` once, matches sessions to
    worktree paths, and returns a mapping of worktree_id to session IDs
    that were discovered.  The caller is responsible for writing the
    entries into the tracking YAMLs.

    Only processes records whose ``sessions`` field is empty (``None``
    or ``[]``).  Records with populated session lists are skipped.

    **This is the single sanctioned session-state sweep** (invariant:
    ``docs/patterns/session-state-access.md``). Every other path resolves a
    session by exact id; this repair is the *only* code that may iterate the
    state root, and it is invoked explicitly (the ``backfill-sessions`` verb /
    ``doctor``), never implicitly on a routine read. Parsed with the C YAML
    loader since this is the lone remaining O(sessions) path.
    """
    from .session_backfill import backfill_sessions as discover

    return discover(records, strict=strict)


# Copilot CLI event types that render meaningfully in a transcript view.
# Mirrors the renderable subset a conversation browser needs (messages,
# tool calls + results, lifecycle markers) while dropping low-level noise.
_RENDERABLE_EVENT_TYPES = frozenset({
    "user.message",
    "assistant.message",
    "tool.execution_start",
    "tool.execution_complete",
    "session.start",
    "session.model_change",
    "session.task_complete",
    "subagent.started",
    "subagent.completed",
    "session.info",
    "session.warning",
})


def _has_live_session(entry: Path) -> bool:
    """Whether a session dir has a live Copilot process (via lock files)."""
    for lock_file in entry.glob("inuse.*.lock"):
        parts = lock_file.stem.split(".")
        if len(parts) >= 2:
            try:
                lock_pid = int(parts[1])
            except ValueError:
                continue
            if _call_is_copilot_process(lock_pid, lock_path=lock_file):
                return True
    return False


def _session_meta(session_dir: Path, session_id: str) -> dict[str, Any] | None:
    """Read one session's display metadata from its session-state directory.

    Returns a dict with id, name (summary/title), cwd, branch, created_at,
    updated_at, event_count, turn_count, and a live flag -- or None if the
    directory is missing or is a stale stub (no conversation data).
    Detached parent-continuation sessions are excluded (return None).
    """
    entry = session_dir / session_id
    if not entry.is_dir():
        return None
    if _is_detached_session(entry):
        return None
    events_file = entry / "events.jsonl"
    if not (entry / "session.db").exists() and not events_file.exists():
        return None

    ws_data: dict[str, Any] = {}
    ws_file = entry / "workspace.yaml"
    if ws_file.exists():
        try:
            with open(ws_file, encoding="utf-8") as f:
                loaded = yaml.load(f, Loader=_YamlSafeLoader)
            if isinstance(loaded, dict):
                ws_data = loaded
        except Exception:
            ws_data = {}

    event_count = 0
    turn_count = 0
    if events_file.exists():
        try:
            with open(events_file, encoding="utf-8", errors="replace") as ef:
                for line in ef:
                    event_count += 1
                    if '"user.message"' in line:
                        turn_count += 1
        except OSError:
            pass

    _placeholder = ("", "|-", "|", ">-", ">", "null", "Untitled")
    title = ""
    summary = ws_data.get("summary", "")
    if isinstance(summary, str) and summary.strip() and summary not in _placeholder:
        title = summary.strip()
    if not title:
        name = ws_data.get("name", "")
        if isinstance(name, str) and name.strip() and name not in _placeholder:
            title = name.strip()

    return {
        "id": session_id, "name": title,
        "cwd": str(ws_data.get("cwd", "")), "branch": str(ws_data.get("branch", "")),
        "created_at": str(ws_data.get("created_at", "")),
        "updated_at": str(ws_data.get("updated_at", "")),
        "event_count": event_count, "turn_count": turn_count, "live": _has_live_session(entry),
    }


def session_cwd(session_id: str) -> Path | None:
    """Return the recorded CWD for one valid local Copilot session."""
    meta = _session_meta(_session_state_dir(), session_id)
    if not meta:
        return None
    cwd = str(meta.get("cwd", "")).strip()
    if not cwd:
        return None
    path = Path(cwd).expanduser()
    return path if path.is_dir() else None


def list_worktree_sessions(record: tracking.WorktreeRecord) -> list[dict[str, Any]]:
    """Enumerate the Copilot sessions associated with a worktree.

    Uses the worktree's session registry (``record.sessions``) and
    random-accesses only those session dirs. Per the invariant (GH #198) a
    pre-registry record (``sessions is None``) is **not** auto-backfilled here
    -- that would sweep all of session-state on a routine read. Until an
    explicit backfill (``agent-worktrees backfill-sessions`` / ``doctor``) runs,
    such a worktree lists no sessions. Each entry carries display metadata (see
    :func:`_session_meta`).  Sorted newest-first by ``updated_at``.
    """
    session_dir = _session_state_dir()
    if not session_dir.exists() or not record.worktree_path:
        return []

    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(sid: str) -> None:
        if sid in seen:
            return
        meta = _session_meta(session_dir, sid)
        if meta is not None:
            seen.add(sid)
            out.append(meta)

    sessions = getattr(record, "sessions", None)
    if sessions is not None:
        for entry in sessions:
            _add(entry.session_id)
    else:
        # Invariant (GH #198): pre-registry records are NOT auto-backfilled
        # here -- an implicit backfill sweeps all of session-state, which a
        # routine read must never do. Backfill is an explicit maintenance
        # action (``agent-worktrees backfill-sessions`` / ``doctor``); until it
        # runs, a pre-registry worktree simply lists no sessions.
        pass

    out.sort(key=lambda s: s.get("updated_at", ""), reverse=True)

    # session-lifecycle: stamp the ASSERTED lifecycle onto each entry so a
    # consumer (agent-bridge -> Neuron Forge) can resolve the head-first current
    # session and badge the rest "no longer current" (agent-fabric
    # single-current-session-per-worktree, Phase 4). ``state`` is the per-session
    # SessionEntry.state (default ``active`` for legacy/backfill entries with no
    # stamp); ``is_head`` marks the one session ``resolved_head_session``
    # derives as current. Derived, not a rival store -- consumers read this, they
    # do not recompute a head of their own.
    head = record.resolved_head_session
    for meta in out:
        sid = meta.get("id")
        entry = record.session_entry(sid) if sid else None
        meta["state"] = entry.state if entry is not None else "active"
        meta["is_head"] = sid is not None and sid == head
        if entry is not None:
            meta["started_at_marker"] = entry.started_at
            meta["ended_at_marker"] = entry.ended_at
            meta["activations"] = [
                {
                    "ordinal": activation.ordinal,
                    "started_at": activation.started_at,
                    "start_recorded_at": activation.start_recorded_at,
                    "start_source": activation.start_source,
                    "ended_at": activation.ended_at,
                    "end_recorded_at": activation.end_recorded_at,
                    "end_source": activation.end_source,
                }
                for activation in entry.activations
            ]
    return out


def read_session_transcript(
    session_id: str,
    *,
    tail: int | None = None,
) -> list[dict[str, Any]]:
    """Return the renderable events for a single Copilot session.

    Reads ``~/.copilot/session-state/<session_id>/events.jsonl`` and
    returns the subset of events that render meaningfully in a transcript
    view (see ``_RENDERABLE_EVENT_TYPES``).  When *tail* is a positive integer,
    reads backwards from EOF and returns at most the newest *tail* renderable
    events in chronological order.  Returns an empty list if the session or
    its event log is absent.
    """
    valid_session_id = validate_session_id(session_id)
    if valid_session_id is None:
        return []
    session_dir = _session_state_dir()
    events_file = session_dir / valid_session_id / "events.jsonl"
    if not events_file.is_file():
        return []

    if tail is not None:
        if tail <= 0:
            return []
        from . import session_tail as session_tail_mod

        return session_tail_mod.read_renderable_transcript_tail(
            events_file,
            _RENDERABLE_EVENT_TYPES,
            tail=tail,
        )

    events: list[dict[str, Any]] = []
    try:
        with open(events_file, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(ev, dict) and ev.get("type", "") in _RENDERABLE_EVENT_TYPES:
                    events.append(ev)
    except OSError:
        return []
    return events

def _event_text(ev: dict[str, Any]) -> str:
    """Extract the displayable text from a user/assistant message event.

    Both carry the turn text under ``data.content``; an assistant turn that is
    *only* tool calls has an empty ``content`` (its work is the tool requests,
    not prose). Returns the stripped text, or "" when there is nothing to show.
    """
    data = ev.get("data")
    if not isinstance(data, dict):
        return ""
    content = data.get("content", "")
    return content.strip() if isinstance(content, str) else ""


def session_message_tail(session_id: str, *, limit: int = 3) -> dict[str, Any]:
    """Return the last *limit* message-bearing turns for one session as JSON."""
    from . import session_tail as session_tail_mod

    return session_tail_mod.session_message_tail(session_id, limit=limit)


def recent_worktree_messages(record: tracking.WorktreeRecord, *, limit: int = 3) -> dict[str, Any]:
    """The latest session's last *limit* message-bearing turns as JSON."""
    lim = max(1, int(limit))
    sess_list = list_worktree_sessions(record)
    if not sess_list:
        return {
            "session_id": None,
            "messages": [],
            "count": 0,
            "ending": {"state": "complete", "cut_off_mid_turn": False,
                       "ended_on_unanswered_offer": False,
                       "last_event_type": None, "last_event_timestamp": ""},
        }
    session_id = sess_list[0]["id"]
    payload = session_message_tail(session_id, limit=lim)
    return {
        "session_id": session_id,
        "messages": payload["turns"],
        "count": payload["count"],
        "ending": payload["ending"],
    }


@dataclass
class MuxInfo:
    """Multiplexer session status for a worktree."""

    exists: bool = False
    """Whether a tmux/psmux session exists for this worktree."""

    clients: int | None = None
    """Number of attached terminal clients, or None if unknown."""

    observed: bool = True
    """False only for an explicitly unavailable passive display observation."""

    @property
    def attached(self) -> bool | None:
        """Whether a human terminal is attached.

        Returns None if client count is unknown (e.g. psmux fallback).
        """
        if self.clients is None:
            return None
        return self.clients > 0


@dataclass
class LiveVerdict:
    """Authoritative single-worktree liveness, for the menu-open / Enter moments.

    The picker-populate path derives liveness cheaply and in bulk (batched
    ``list-sessions`` + the per-worktree session registry). This verdict is the
    opposite trade: the *truth* for the ONE worktree the operator is about to act
    on, paid for only at (a) Actions-menu open and (b) Enter->Open/Resume. It
    keeps mux occupancy separate from lock-backed Copilot activity. A live
    native session lock must have a CWD inside the addressed checkout; a bare
    Copilot counts, while a mux shell without Copilot does not.
    """

    active: bool = False
    """A live lock-backed Copilot session has a matching worktree CWD."""

    mux_live: bool = False
    """A ``wt-<id>`` mux session exists."""

    mux_clients: int = 0
    """Attached terminal clients on the mux session (0 when unknown/none)."""

    live_session_ids: list[str] = field(default_factory=list)
    """Session ids with a live ``inuse.<pid>.lock`` (a bound Copilot process)."""

    bare: bool = False
    """A bound Copilot exists with NO mux ancestor (an un-muxed/orphaned one)."""

    source: str = "none"
    """Observed signals: ``mux`` | ``lock`` | ``both`` | ``none``.

    A mux-only source does not imply Copilot activity.
    """

    probes_ok: bool = True
    """False when either the mux or the reclaim/lock probe raised and was
    swallowed to a default/partial result (see :func:`verify_worktree_active`'s
    own best-effort contract). A caller that needs to distinguish "verified
    live/inactive" from "we couldn't actually tell" (e.g. a status-bundle
    consumer wrapping this verdict with its own ``confirmed`` marker) should
    check this rather than assume every returned verdict is fully probed."""

    mux_probe_ok: bool = True
    """False when ``mux_status_many`` failed, independently of lock probes.
    Cold-start prompts also require aggregate ``probes_ok``: an un-muxed
    Copilot forbids them even when mux absence is confirmed."""
    bound_probe_ok: bool = True
    unavailable_observations: list[str] = field(default_factory=list)


def verify_worktree_active(record: tracking.WorktreeRecord, *, strict: bool = False) -> LiveVerdict:
    """Verify independent mux occupancy and matching-CWD Copilot activity.
    Use this point-in-time probe for individual actions, not fleet population.
    Probe failures retain successful signals and set ``probes_ok=False``.
    """
    from . import cleanup_liveness, reclaim

    wt_id = record.worktree_id
    probes_ok = mux_probe_ok = bound_probe_ok = True
    unavailable: list[str] = []
    try:
        info = mux_status_many([wt_id], strict=True).get(wt_id) or MuxInfo()
    except Exception as exc:
        logging.getLogger(__name__).warning("Could not verify worktree mux presence: %s", exc)
        info = MuxInfo()
        probes_ok = mux_probe_ok = False
        cleanup_liveness.note_unavailable(unavailable, f"mux presence: {exc}" if str(exc) else "mux presence observation is unavailable")
    mux_live = bool(info.exists)

    bound: list[dict[str, Any]] = []
    groups = [[entry.session_id] for entry in (getattr(record, "sessions", None) or ())] or [[]]
    for session_ids in groups:
        try:
            worktree_path = getattr(record, "worktree_path", "")
            if not worktree_path:
                raise ValueError("Worktree working directory is unavailable")
            binding_options: dict[str, Any] = {"strict": True} if strict else {}
            bound.extend(reclaim.resolve_bound_copilots(
                worktree_id=wt_id, worktree_path=worktree_path,
                session_ids=session_ids, **binding_options,
            ))
        except Exception as exc:
            logging.getLogger(__name__).warning("Could not verify registered Copilot bindings: %s", exc)
            probes_ok = bound_probe_ok = False
            cleanup_liveness.note_unavailable(unavailable, str(exc) or "Registered session binding observation is unavailable")
    live_ids = sorted({b["session_id"] for b in bound if b.get("session_id")})
    bare = any(b.get("homing") == "bare" for b in bound)
    lock_live = bool(live_ids)

    if mux_live and lock_live:
        source = "both"
    elif mux_live:
        source = "mux"
    elif lock_live:
        source = "lock"
    else:
        source = "none"

    return LiveVerdict(
        active=lock_live, mux_live=mux_live, mux_clients=(info.clients or 0),
        live_session_ids=live_ids, bare=bare, source=source, probes_ok=probes_ok,
        mux_probe_ok=mux_probe_ok, bound_probe_ok=bound_probe_ok,
        unavailable_observations=unavailable,
    )


def mux_session_name(worktree_id: str) -> str:
    """Multiplexer session name for a worktree, safe to use as a target spec.

    Both tmux and psmux parse ``.`` in a target as the ``window.pane``
    separator, so a worktree id containing a dot produces a session that can be
    *created* but never addressed again::

        $ tmux new-session -d -s wt-host.local-linux-20260828-113232-c3c7   # ok
        $ tmux has-session -t '=wt-host.local-linux-20260828-113232-c3c7'
        can't find window: wt-host

    Worktree ids embed the machine name, and a machine keyed by its raw
    hostname is routinely dotted (every default macOS box is ``<name>.local``),
    so the launcher created a session and then failed every subsequent
    ``has-session`` / ``attach-session`` / ``set-option`` against it. The ``=``
    exact-match prefix does not help: the target is split on ``.`` before the
    session name is matched.

    Map ``.`` to ``_``. This is a no-op for the dot-free ids that most machines
    already produce, so it does not orphan their running sessions.
    """
    return "wt-" + (worktree_id or "base").replace(".", "_")


def mux_session_index(known_ids: Iterable[str]) -> dict[str, str]:
    """Map mux session name -> worktree id, for O(1) repeated resolution.

    Build once and pass as ``index=`` when resolving many sessions; otherwise a
    per-session scan over every known id is O(sessions x records).
    """
    return {mux_session_name(wt_id): wt_id for wt_id in known_ids}


def worktree_id_from_mux_session(
    session_name: str,
    known_ids: Iterable[str] = (),
    *,
    index: dict[str, str] | None = None,
) -> str:
    """Inverse of :func:`mux_session_name` -- session name -> worktree id.

    The ``.`` -> ``_`` mapping is **lossy**, so stripping the ``wt-`` prefix does
    not recover a dotted id. Resolve against *known_ids* (ids we already hold,
    e.g. from the tracking records) and only fall back to the stripped name,
    which stays correct for the dot-free ids most machines produce.

    Callers that use the result as a record key MUST pass *known_ids* (or a
    prebuilt *index*): a lookup miss can be read as "untracked" and a tracked
    session reaped.
    """
    if not session_name.startswith("wt-"):
        return ""
    if index is None:
        index = mux_session_index(known_ids)
    return index.get(session_name) or session_name[len("wt-"):]


def has_mux_session(
    worktree_id: str, *, strict: bool = False, timeout: float = 5,
) -> bool:
    """Probe mux presence; Windows caps the timeout at five seconds."""
    import subprocess
    from agent_procutil import no_window_kwargs

    sess_name = mux_session_name(worktree_id)
    if platform.system() == "Windows":
        from .psmux_observation import session_status

        return session_status(
            [worktree_id], strict=strict, timeout=min(timeout, 5),
        )[worktree_id].exists
    else:
        cmd = ["tmux", "has-session", "-t", f"={sess_name}"]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=timeout, **no_window_kwargs())
        if strict:
            from .mux_list_result import confirmed_has_session
            return confirmed_has_session(sess_name, result, binary=cmd[0])
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        if strict:
            raise
        return False


def _list_mux_sessions(*, strict: bool = False, timeout: float = 5) -> dict[str, int] | None:
    """Return client counts, or None when passive listing is unavailable."""
    if platform.system() == "Windows":
        import time
        from .psmux_observation import list_session_counts

        deadline = time.monotonic() + timeout
        counts = list_session_counts(timeout=timeout)
        if counts is None and (remaining := deadline - time.monotonic()) > 0.2:
            counts = list_session_counts(timeout=remaining)
        return counts
    import subprocess
    from agent_procutil import no_window_kwargs
    from .mux_list_result import is_empty_psmux_listing, is_empty_tmux_listing, parse_session_counts

    binary = _mux_bin()
    cmd = [binary, "list-sessions", "-F", "#{session_name}:#{session_attached}"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **no_window_kwargs())
        if result.returncode != 0:
            empty = (
                is_empty_psmux_listing(result) if _is_psmux(binary)
                else is_empty_tmux_listing(binary, result)
            )
            return {} if empty else None
        if (result.stderr or "").strip():
            return None
        try:
            return parse_session_counts(result.stdout, strict=True)
        except ValueError:
            if strict:
                raise
            return None
    except (OSError, subprocess.TimeoutExpired):
        # OSError covers FileNotFoundError (mux not installed) as well as
        # spawn failures such as WinError 4551 (Application Control policy
        # blocked the executable). Degrade gracefully instead of crashing.
        return None


def _mux_session_activity() -> dict[str, int]:
    """Query each mux session's last-activity time (epoch seconds).

    ``#{session_activity}`` reflects real pane output/input, so a session whose
    Copilot is mid-turn or running a background task reads *recent*, while one
    parked idle at a prompt goes stale -- exactly the signal the reaper needs to
    never kill a **busy** session (#713). Returns ``session_name -> epoch``;
    ``{}`` when the mux or the field is unavailable (both tmux and psmux support
    it, but degrade safely to an empty map rather than crash).
    """
    import subprocess

    if platform.system() == "Windows":
        return {}
    cmd = ["tmux", "list-sessions", "-F",
           "#{session_name}:#{session_activity}"]
    out: dict[str, int] = {}
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if result.returncode != 0:
            return {}
        for line in result.stdout.strip().splitlines():
            if ":" not in line:
                continue
            name, _, ts = line.rpartition(":")
            try:
                out[name] = int(ts)
            except ValueError:
                continue
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return out


def mux_status_many(worktree_ids: list[str], *, strict: bool = False) -> dict[str, MuxInfo]:
    """Get mux status, requiring confirmed absence for authoritative callers."""
    import subprocess

    result: dict[str, MuxInfo] = {}
    if not worktree_ids:
        return result
    if platform.system() == "Windows":
        from .psmux_observation import session_status

        return session_status(worktree_ids, strict=strict)

    all_sessions = _list_mux_sessions(strict=True) if strict else _list_mux_sessions()
    if all_sessions is not None:
        for wt_id in worktree_ids:
            sess_name = mux_session_name(wt_id)
            if sess_name in all_sessions:
                result[wt_id] = MuxInfo(exists=True, clients=all_sessions[sess_name])
            else:
                result[wt_id] = MuxInfo(exists=False, clients=0)
    else:
        # Fallback: per-worktree has-session (no client count available)
        for wt_id in worktree_ids:
            try:
                exists = has_mux_session(wt_id, strict=True)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                if strict:
                    raise
                from .mux_list_result import MuxObservationUnavailable
                raise MuxObservationUnavailable("Passive mux presence observation failed") from exc
            result[wt_id] = MuxInfo(exists=exists, clients=None)

    return result


_DEFAULT_MUX_STATUS_MANY = mux_status_many


def mux_status_for_display(worktree_ids: list[str]) -> dict[str, MuxInfo]:
    """Keep independent display facts usable without inventing mux negatives."""
    if platform.system() == "Windows" and mux_status_many is _DEFAULT_MUX_STATUS_MANY:
        from .psmux_observation import display_status

        return display_status(worktree_ids)
    from .mux_list_result import MuxObservationUnavailable

    try:
        return mux_status_many(worktree_ids)
    except MuxObservationUnavailable:
        return {wt_id: MuxInfo(observed=False) for wt_id in worktree_ids}


def kill_tmux_session(worktree_id: str) -> bool:
    """Kill the multiplexer session associated with a worktree, if one exists.

    Uses tmux on Linux/WSL and psmux on Windows.

    Returns True if a session was killed, False if none existed or the
    multiplexer is not available.
    """
    import subprocess

    sess_name = mux_session_name(worktree_id)
    if platform.system() == "Windows":
        cmd = ["psmux", "kill-session", "-t", sess_name]
    else:
        cmd = ["tmux", "kill-session", "-t", f"={sess_name}"]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=5)
        killed = result.returncode == 0
        try:
            from . import reap_audit
            reap_audit.record("mux-session", sess_name,
                              reason="kill_tmux_session", killed=killed,
                              worktree_id=worktree_id)
        except Exception:
            pass
        return killed
    except (OSError, subprocess.TimeoutExpired):
        # OSError covers FileNotFoundError (mux not installed) as well as
        # spawn failures such as WinError 4551 (Application Control policy
        # blocked the executable). Degrade gracefully instead of crashing.
        return False


def _mux_send_keys(worktree_id: str, keys: str) -> bool:
    """Send a key sequence to a worktree's mux pane (tmux/psmux ``send-keys``).

    ``keys`` uses tmux key syntax (e.g. ``"C-c"`` for Ctrl-C). Returns True if
    the command succeeded, False if the session/mux is gone or unavailable.
    """
    import subprocess

    sess_name = mux_session_name(worktree_id)
    if platform.system() == "Windows":
        cmd = ["psmux", "send-keys", "-t", sess_name, keys]
    else:
        # ``send-keys`` needs a *pane* target: the bare ``=wt-<id>`` exact-match
        # form (valid for has-session/kill-session) is rejected as "can't find
        # pane", so append ``:`` to address the session's active pane while
        # keeping the ``=`` exact-session match (avoids hitting a ``wt-<id>-x``
        # sibling).
        cmd = ["tmux", "send-keys", "-t", f"={sess_name}:", keys]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=5)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def graceful_quit_mux_session(
    worktree_id: str,
    *,
    settle_timeout: float = 6.0,
    poll_interval: float = 0.3,
    ctrl_c_gap: float = 0.5,
    escalate_after: float = 1.5,
) -> bool:
    """Ask a worktree's interactive Copilot to quit via double/conditional-triple Ctrl-C."""
    import time

    if not has_mux_session(worktree_id):
        return True

    def _dropped_within(window: float) -> bool:
        """Poll until the session drops or ``window`` seconds elapse."""
        deadline = time.monotonic() + window
        while time.monotonic() < deadline:
            if not has_mux_session(worktree_id):
                return True
            time.sleep(poll_interval)
        return not has_mux_session(worktree_id)

    # First Ctrl-C. If the first send fails the mux is already gone.
    if not _mux_send_keys(worktree_id, "C-c"):
        return not has_mux_session(worktree_id)
    time.sleep(ctrl_c_gap)
    # Second Ctrl-C, ``ctrl_c_gap`` after the first (default 0.5 s, within
    # Copilot's 300-800 ms double-interrupt window) -- the native clean quit.
    _mux_send_keys(worktree_id, "C-c")

    # Give the double-interrupt a *brief* window to land: Copilot flushes and
    # persists its session state, then exits, dropping the pane's only command.
    escalate_at = min(max(escalate_after, 0.0), settle_timeout)
    if _dropped_within(escalate_at):
        return True

    # Still alive after two -- deliver the conditional THIRD Ctrl-C, then wait
    # out the remaining budget before the caller resorts to a hard kill.
    _mux_send_keys(worktree_id, "C-c")
    return _dropped_within(settle_timeout - escalate_at)


def restart_worktree_copilot(
    worktree_id: str,
    *,
    graceful: bool = True,
    settle_timeout: float = 6.0,
    driver: str | None = None,
) -> dict[str, Any]:
    """Stop a worktree's interactive Copilot without removing the git worktree."""
    from . import psmux_restore_store, session_driver

    try:
        had_session = psmux_restore_store.persist_stop_and_check_mux(worktree_id)
    except Exception as exc:
        return {"worktree_id": worktree_id, "had_session": has_mux_session(worktree_id), "method": "failed", "ok": False, "error": f"could not persist Stop intent: {exc}"}
    captured = mux_session_env_var(worktree_id, session_driver.ENV_VAR) if had_session and driver is None else None
    driver_fields, driver_err = session_driver.prepare_restart_driver(
        worktree_id, had_session=had_session, driver=driver, captured=captured,
    )
    if driver_err is not None:
        return driver_err
    if not had_session:
        _stamp_mux_live_quiet(worktree_id, False)
        return {"worktree_id": worktree_id, "had_session": False, "method": "none", "ok": True, **driver_fields}
    if graceful:
        from . import pane_lifecycle

        active_pane = mux_active_pane(worktree_id)
        if active_pane:
            terminate = pane_lifecycle.pane_terminate(
                active_pane,
                mux_session=mux_session_name(worktree_id),
                # Preserve the old graceful budget, then add the primitive's
                # short post-kill settle window on top.
                overall_budget=settle_timeout + 1.5,
            )
            method = str(terminate.get("method") or "")
            if method in {"graceful", "graceful-signature-confirmed"} and terminate.get("ok"):
                _stamp_mux_live_quiet(worktree_id, False)
                return {
                    "worktree_id": worktree_id, "had_session": True,
                    "method": "graceful", "ok": True, **driver_fields,
                }
            if method == "hard" and terminate.get("ok"):
                _stamp_mux_live_quiet(worktree_id, False)
                return {
                    "worktree_id": worktree_id, "had_session": True,
                    "method": "hard", "ok": True, **driver_fields,
                }
            if method == "already-gone" and not has_mux_session(worktree_id):
                _stamp_mux_live_quiet(worktree_id, False)
                return {
                    "worktree_id": worktree_id, "had_session": False,
                    "method": "none", "ok": True, **driver_fields,
                }
            # ``last-window-skip`` is right for handoff retire, but restart's
            # explicit job is to stop that session, so keep falling back.
    killed = kill_tmux_session(worktree_id)
    if killed:
        _stamp_mux_live_quiet(worktree_id, False)
    return {
        "worktree_id": worktree_id, "had_session": True,
        "method": "hard" if killed else "failed", "ok": killed, **driver_fields,
    }


def _stamp_mux_live_quiet(worktree_id: str, live: bool) -> None:
    """Best-effort #4057 cached-liveness stamp; never disturbs the caller."""
    try:
        from . import psmux_restore_store, tracking
        # sync: this is a lifecycle transition (post-kill), not the render path,
        # and durability before the next populate is preferred over off-loading.
        tracking.stamp_mux_live(worktree_id, live, sync=True)
        if not live:
            psmux_restore_store.persist_explicit_stop_for_worktree(worktree_id)
    except Exception:
        pass


# ── Live-cutover handoff mux primitives (issue #2250) ─────────────────────
# A live handoff spawns a *seeded successor* Copilot in a NEW window of the
# same ``wt-<id>`` session (preserving session identity + status bar), cuts the
# operator over to it, and later retires the OLD pane. These helpers are the
# platform-aware mux verbs behind ``agent-worktrees handoff-cutover``.

# Identity env vars stripped from a child Copilot so the session carries no
# ambient project/worktree identity (in-session tools resolve from CWD). Mirror
# of the ``env -u`` prefix in launch-session.sh.
_IDENTITY_ENV_VARS = ("WORKTREE_PROJECT", "WORKTREE_ID")

# Space-free transport flags for a native Copilot
# ``--interactive <prompt>`` launch. psmux flattens the pane command argv before
# CreateProcess, so the multi-word prompt travels as base64 to the pane wrapper.
# A receipt token lets the parent verify that the wrapper decoded and appended
# the real argument before declaring the successor seeded.
_LEGACY_RUNTIME_DIR = ".agent-worktrees"  # marketplace-isolation: allow legacy-compatibility
_LEGACY_BIN_DIR = "~/.agent-worktrees/bin"  # marketplace-isolation: allow legacy-compatibility

def _initial_prompt_receipt_path(token: str) -> Path:
    """Return the wrapper receipt path for one generated prompt token."""
    return Path.home() / _LEGACY_RUNTIME_DIR / "handoff-prompt-receipts" / token


def _mux_session_target(worktree_id: str, mux_bin: str) -> str:
    """Session target string. tmux uses the ``=`` exact-match prefix; psmux
    does not support it (rejected as an unknown session)."""
    return _mux_named_session_target(mux_session_name(worktree_id), mux_bin)

def _mux_named_session_target(session_name: str, mux_bin: str) -> str:
    """Return an exact mux target for an already-known session name."""
    sess = str(session_name)
    return sess if _is_psmux(mux_bin) else f"={sess}"


def mux_session_env_var(
    worktree_id: str, name: str, *, mux: str | None = None, timeout: float = 2.0,
) -> str | None:
    """Read one session-local mux variable without consulting the global environment."""
    from . import session_driver

    mux_bin = _mux_bin(mux)
    return session_driver.read_mux_session_env(
        mux_bin, _mux_session_target(worktree_id, mux_bin), name, timeout=timeout,
    )


def current_mux_session(
    pane_id: str | None = None,
    *,
    mux: str | None = None,
) -> str | None:
    """Return the mux session containing ``pane_id`` (or this process).

    Unlike worktree launch sessions, an adopted anchor may be running inside a
    caller-owned mux whose name is not ``wt-<id>``.  Handoff cutover uses this
    exact lookup rather than guessing a synthetic session name.
    """
    import subprocess

    mux_bin = _mux_bin(mux)
    argv = [mux_bin, "display-message", "-p"]
    if pane_id:
        argv += ["-t", pane_id]
    argv.append("#{session_name}")
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0:
            return None
        name = result.stdout.strip()
        return name or None
    except (OSError, subprocess.TimeoutExpired):
        return None


def has_mux_session_named(
    session_name: str, *, mux: str | None = None, timeout: float = 5,
) -> bool:
    """Check whether an exact, caller-supplied mux session exists."""
    import subprocess

    mux_bin = _mux_bin(mux)
    if _is_psmux(mux_bin):
        from .psmux_observation import named_session_exists

        return named_session_exists(session_name, timeout=min(timeout, 5))
    target = _mux_named_session_target(session_name, mux_bin)
    try:
        result = subprocess.run(
            [mux_bin, "has-session", "-t", target],
            capture_output=True,
            timeout=timeout,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _mux_pane_cmd(
    worktree_id: str,
    cmd: list[str],
    *,
    is_tmux: bool,
    pane_wrapper: str | None = None,
    initial_prompt: str | None = None,
    prompt_receipt: str | None = None,
    mux_bin: str | None = None,
    session_name: str | None = None,
) -> list[str]:
    """Build the in-pane command vector shared by new-window and new-session.

    On Linux/WSL (tmux) the command is prefixed with ``env -u <identity vars>``
    and wrapped by ``pane-wrapper.sh`` (when present). On Windows (psmux) the
    server env is already identity-clean; ``pane-wrapper.ps1`` preserves the
    verbatim child argv from a one-shot JSON argument manifest. Only the quoted
    wrapper and manifest paths cross psmux's space-joined command boundary.

    Native interactive handoff seeding requires the wrapper: without it there is
    no safe place after psmux to reconstruct the multi-word prompt, so failing
    the spawn is safer than opening an unseeded successor.
    """
    controls = prompt_controls(initial_prompt, prompt_receipt)
    wrapper = pane_wrapper
    if wrapper is None:
        from .manager_launch_cli import _usable_worktree_manager_launcher_dir

        launch_dir = _usable_worktree_manager_launcher_dir()
        if launch_dir is not None and all(
            (launch_dir / name).is_file()
            for name in (("pane-wrapper.sh",) if is_tmux else ("pane-wrapper.ps1", "pane-launch.ps1"))
        ):
            wrapper = str(launch_dir / ("pane-wrapper.sh" if is_tmux else "pane-wrapper.ps1"))
    if wrapper is None:
        name = "pane-wrapper.sh" if is_tmux else "pane-wrapper.ps1"
        wrapper = os.path.expanduser(f"{_LEGACY_BIN_DIR}/{name}")
    if wrapper and os.path.isfile(wrapper) and os.access(wrapper, os.R_OK):
        from .session_shell import prepare_for_mux

        wrapper, boundary_controls = prepare_for_mux(
            worktree_id, wrapper, is_tmux=is_tmux, mux_bin=mux_bin, session_name=session_name,
        )
        controls = [*boundary_controls, *controls]
        if is_tmux:
            clean: list[str] = ["env"]
            for var in _IDENTITY_ENV_VARS:
                clean += ["-u", var]
            return clean + [
                "bash", wrapper, "--aw-wt", worktree_id, *controls, *cmd,
            ]
        return file_mux_pane_cmd(wrapper, ["-AwWt", worktree_id, *controls], cmd=cmd)
    if controls:
        raise RuntimeError(
            "pane wrapper is required for launch receipt or native interactive prompt transport"
        )
    if not is_tmux:
        # psmux fallback: run verbatim; keep every element single-token.
        return list(cmd)
    clean = ["env"]
    for var in _IDENTITY_ENV_VARS:
        clean += ["-u", var]
    return clean + list(cmd)


def build_mux_new_window_argv(
    worktree_id: str,
    work_dir: str,
    cmd: list[str],
    env: dict[str, str] | None = None,
    *,
    mux: str | None = None,
    pane_wrapper: str | None = None,
    initial_prompt: str | None = None,
    prompt_receipt: str | None = None,
    session_name: str | None = None,
) -> list[str]:
    """Build the argv to open a new window in a mux session running ``cmd``.

    Mirrors the launcher's pane construction: the command is wrapped by the
    platform pane-wrapper when present; Linux/WSL additionally strips ambient
    identity vars. Profile env is re-propagated with ``-e`` for parity regardless
    of session-env inheritance. ``session_name`` defaults to ``wt-<id>``;
    adopted-anchor cutover passes the current caller-owned mux session instead.
    ``-P -F '#{pane_id}'`` prints the new pane id.
    """
    mux_bin = _mux_bin(mux)
    is_tmux = not _is_psmux(mux_bin)
    target = (
        _mux_named_session_target(session_name, mux_bin)
        if session_name
        else _mux_session_target(worktree_id, mux_bin)
    )

    argv = [mux_bin, "new-window", "-P", "-F", "#{pane_id}", "-t", target]
    if work_dir:
        argv += ["-c", work_dir]
    for key, val in (env or {}).items():
        argv += ["-e", f"{key}={val}"]

    pane_cmd = _mux_pane_cmd(
        worktree_id,
        cmd,
        is_tmux=is_tmux,
        pane_wrapper=pane_wrapper,
        initial_prompt=initial_prompt,
        prompt_receipt=prompt_receipt,
        mux_bin=mux_bin,
        session_name=session_name,
    )

    # No ``--`` separator: mux option parsing stops at the first non-option
    # token (``env`` / the launcher binary), so the rest is taken as the
    # command verbatim -- matching launch-session.{sh,ps1}'s new-session call.
    argv += pane_cmd
    return argv


def build_mux_new_session_argv(
    worktree_id: str,
    work_dir: str,
    cmd: list[str],
    env: dict[str, str] | None = None,
    *,
    mux: str | None = None,
    pane_wrapper: str | None = None,
    initial_prompt: str | None = None,
    prompt_receipt: str | None = None,
) -> list[str]:
    """Build the argv to create a **detached** ``wt-<id>`` session running ``cmd``.

    The new-session analogue of :func:`build_mux_new_window_argv`, used to
    *embody* a Copilot CLI in a worktree that has no mux session yet (D5). ``-d``
    keeps it detached -- the caller does not attach; the operator (or Neuron
    Forge) attaches later. ``-P -F '#{pane_id}'`` prints the new pane id. Same
    identity-clean + pane-wrapper construction as a new window, so an embodied
    session is indistinguishable from a picker-launched one.
    """
    mux_bin = _mux_bin(mux)
    is_tmux = not _is_psmux(mux_bin)
    sess = mux_session_name(worktree_id)

    argv = [mux_bin, "new-session", "-d", "-s", sess, "-P", "-F", "#{pane_id}"]
    if work_dir:
        argv += ["-c", work_dir]
    for key, val in (env or {}).items():
        argv += ["-e", f"{key}={val}"]

    argv += _mux_pane_cmd(
        worktree_id,
        cmd,
        is_tmux=is_tmux,
        pane_wrapper=pane_wrapper,
        initial_prompt=initial_prompt,
        prompt_receipt=prompt_receipt,
        mux_bin=mux_bin,
        session_name=sess,
    )
    return argv


def mux_new_session(
    worktree_id: str,
    work_dir: str,
    cmd: list[str],
    env: dict[str, str] | None = None,
    *,
    mux: str | None = None,
) -> dict[str, Any]:
    """Create a detached ``wt-<id>`` session running ``cmd``; return its pane.

    Returns ``{ok, session, new_pane, error, created}``. Detached, so the caller does not
    take over a terminal -- the embodied Copilot registers itself with the local
    bridge (Phase 1), which is how the spawn is later verified and viewed.
    """
    import subprocess
    from . import windows_worktree_mux

    sess = mux_session_name(worktree_id)
    argv: list[str] = []
    try:
        r = windows_worktree_mux.create(
            argv, binary=_mux_bin(mux), session=sess,
            prepare=lambda: build_mux_new_session_argv(
                worktree_id, mux_creation.pane_work_dir(work_dir), cmd, env, mux=mux,
            ),
        )
        if r is None:
            if argv:
                cleanup_mux_pane_args(argv)
            return {
                "ok": True, "session": sess, "new_pane": None, "error": None, "created": False,
            }
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
        if not isinstance(e, (subprocess.TimeoutExpired, mux_creation.CreationUncertain)):
            cleanup_mux_pane_args(argv)
        return {"ok": False, "session": sess, "new_pane": None, "error": str(e)}
    if r.returncode != 0:
        cleanup_mux_pane_args(argv)
        return {
            "ok": False, "session": sess, "new_pane": None,
            "error": r.stderr.strip() or f"exit {r.returncode}",
        }
    # Stage 2 (mux_session_assigned): the programmatic cutover path's own
    # emitter -- the ordinary-launch path already emits mux_attached (mapped
    # to the same stage) from bin/launch-session.{sh,ps1}.
    from . import mux_session_options

    selected_mux = argv[0] if argv else mux
    mux_session_options.apply_mux_session_options(sess, mux=selected_mux)
    activity.log_event(
        "mux_session_assigned", worktree_id=worktree_id, mux_session=sess,
        method="mux_new_session",
    )
    return {
        "ok": True, "session": sess,
        "new_pane": r.stdout.strip() or None, "error": None, "created": True,
    }


def mux_available(mux: str | None = None) -> bool:
    """Whether the platform multiplexer binary (psmux/tmux) is even on PATH.

    Distinct from :func:`has_mux_session`, which asks about a *specific*
    worktree's already-running session -- this asks whether the mux tooling
    exists at all. Both ``handoff-cutover`` (an existing live session) and
    ``embody`` (creates one on demand) require this; a host with genuinely no
    mux backend (e.g. a headless coordinator box) needs
    :func:`headless_new_session` instead.
    """
    import shutil

    return shutil.which(_mux_bin(mux)) is not None


def ensure_mux_available(mux: str | None = None) -> bool:
    """Best-effort self-heal a missing multiplexer binary (POSIX only).

    A freshly-provisioned remote venue (a CodeSpace, a trusted container) has
    the Copilot CLI and this plugin's own runtime but, unlike a developer's
    long-lived machine, virtually never has ``tmux`` preinstalled --
    confirmed against a real CodeSpace devcontainer
    (agent-bridge-cli-mode-sessions Phase 4 prep). ``embody``'s whole point
    (a genuinely reattachable CLI-mode session) is unusable without a
    multiplexer, so this attempts a one-shot, non-interactive package-manager
    install before a caller falls back to :func:`headless_new_session`'s
    no-reattach shape.

    Best-effort and silent-safe: never raises, and returns the current
    :func:`mux_available` state unchanged when the multiplexer is already
    present, on Windows (``psmux`` is a separately-installed tool this does
    not attempt to provision), or when no supported package manager /
    passwordless privilege escalation is available. Uses
    ``apt-get``/``dnf``/``yum``/``apk`` directly when already root, else via
    ``sudo -n`` (never prompts for a password -- fails fast instead).
    """
    from .mux_prerequisite import ensure_mux_available as ensure_native

    return ensure_native(mux, available=mux_available)


def headless_new_session(
    worktree_id: str,
    work_dir: str,
    cmd: list[str],
    env: dict[str, str] | None = None,
    *,
    seed: str | None = None,
) -> dict[str, Any]:
    """Launch ``cmd`` as a fully detached background process with **no mux at
    all** (context-handoff-overhaul Phase 3 §4.3's non-mux launch primitive).

    ``handoff-cutover`` requires an already-live mux session for the target
    worktree and ``embody`` requires the mux binary to create one -- neither
    works on a host with no multiplexer present, which is exactly the case an
    ``agent-dispatch`` coordinator-driven fallback launch needs to cover (no
    human is attaching to a pane; the successor just needs to exist and start
    reading its handoff). This spawns the launch command directly via
    ``subprocess.Popen``, detached from this process's controlling terminal
    (``DETACHED_PROCESS`` + a new process group on Windows; a new session on
    POSIX -- the same shape ``agent_dispatch``'s own coordinator autostart
    uses for its detached ``serve`` process), with no pane, no session
    registry entry, and no seed-typing choreography: the seed, when given, is
    passed as a **native** ``--interactive <seed>`` argument directly (the
    full flag name, never the short ``-i`` -- see
    :func:`embody_resume.with_seed`'s own docstring for why), since headless
    has no pane-wrapper argv-mangling to route around (unlike the mux path,
    which must inject the seed as post-launch keystrokes -- see
    :func:`build_mux_new_window_argv`'s ``initial_prompt`` handling).

    Returns ``{ok, pid, error}``. The caller is responsible for verifying the
    launch actually registers with the local bridge -- this only confirms the
    process was *started*, not that Copilot itself came up successfully.
    """
    import subprocess

    from agent_procutil import detached_kwargs

    from .native_arguments import append_native_arguments

    argv = append_native_arguments(cmd, ["--interactive", seed]) if seed else list(cmd)

    full_env = {**os.environ, **(env or {})}
    kwargs: dict[str, Any] = {
        "cwd": work_dir,
        "env": full_env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        **detached_kwargs(),
    }

    try:
        proc = subprocess.Popen(argv, **kwargs)  # noqa: S603 -- fixed argv, caller-built
    except OSError as e:
        return {"ok": False, "pid": None, "error": str(e), "spawned_nothing": True}

    activity.log_event(
        "headless_session_assigned", worktree_id=worktree_id,
        method="headless_new_session", pid=proc.pid,
    )
    return {"ok": True, "pid": proc.pid, "error": None}


from .pane_seed import mux_seed_pane  # noqa: E402,F401 -- re-exported (moved for size)


def mux_copilot_pane(
    worktree_id: str,
    session_id: str | None = None,
    *,
    mux: str | None = None,
) -> str | None:
    """Return the registry-bound Copilot pane for a worktree/session.

    The session registry is the portable authority for pane identity (tmux and
    psmux both expose the pane id in the Copilot pane's environment, while
    custom pane options are not portable).  A recorded pane is returned only
    while it still exists; otherwise this degrades to the historical active-pane
    heuristic.  Best-effort by design: callers must never fail because the mux
    or registry is unavailable.
    """
    try:
        from . import tracking

        record = tracking.load_record_by_id(worktree_id)
        if record is not None:
            target_session = session_id or getattr(record, "resolved_head_session", None)
            entry = record.session_entry(target_session) if target_session else None
            pane = getattr(entry, "pane_id", None) if entry is not None else None
            if isinstance(pane, str):
                pane = pane.strip()
            if pane:
                mux_bin = _mux_bin(mux)
                if _mux_pane_alive(pane, mux_bin):
                    return pane
    except Exception:
        pass

    try:
        if mux is None:
            return mux_active_pane(worktree_id)
        return mux_active_pane(worktree_id, mux=mux)
    except Exception:
        return None


def mux_active_pane(worktree_id: str, *, mux: str | None = None) -> str | None:
    """Return the active pane id (e.g. ``%3``) of ``wt-<id>``'s current window.

    This is the pane the operator is looking at -- the OLD Copilot, captured
    before a cutover so it can be retired afterward. Returns None if the session
    or mux is unavailable.
    """
    return mux_active_pane_named(mux_session_name(worktree_id), mux=mux)


def mux_active_pane_named(
    session_name: str,
    *,
    mux: str | None = None,
) -> str | None:
    """Return the active pane of an exact, caller-supplied mux session."""
    import subprocess

    mux_bin = _mux_bin(mux)
    if _is_psmux(mux_bin):
        from .psmux_observation import active_pane

        return active_pane(session_name)
    target = _mux_named_session_target(session_name, mux_bin)
    if not _is_psmux(mux_bin):
        # display-message takes a pane target, not a session-only target.
        target += ":"
    try:
        result = subprocess.run(
            [mux_bin, "display-message", "-p", "-t", target, "#{pane_id}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            return None
        pane = result.stdout.strip()
        return pane or None
    except (OSError, subprocess.TimeoutExpired):
        return None


def mux_session_for_pane(
    pane_id: str,
    *,
    mux: str | None = None,
) -> str | None:
    """Return the exact mux session currently containing ``pane_id``."""
    return current_mux_session(pane_id, mux=mux)


def mux_focus_pane(
    session_name_or_worktree_id: str,
    pane_id: str,
    *,
    mux: str | None = None,
) -> bool:
    """Make ``pane_id``'s window the current window for one mux session.

    ``session_name_or_worktree_id`` may be the exact mux session name (for an
    adopted anchor or other caller-owned session) or a bare worktree id, in
    which case this resolves ``wt-<id>`` first. Returns ``False`` on any mux
    error or if the pane/session identity cannot be positively confirmed.

    Resolves and targets a **session-qualified** window (``session:window``),
    never a bare pane/window id -- psmux allocates both pane ids (``%N``) and
    window ids (``@N``) *per session*, so a bare id collides across any two
    sessions whose Nth pane/window happens to share a number (confirmed live;
    see issue #2896). ``_mux_qualified_pane_target`` (already fixed for the
    same class of bug in #2892/#2894) both confirms ``pane_id`` genuinely
    belongs to ``session_name`` -- across *every* window in that session, not
    just its currently-active one -- and yields the exact window index to
    select.
    """
    import subprocess

    from . import sessions_pane_retire

    if not session_name_or_worktree_id or not pane_id:
        return False
    mux_bin = _mux_bin(mux)
    session_name = str(session_name_or_worktree_id).strip()
    if not session_name:
        return False
    if not session_name.startswith("wt-"):
        session_name = mux_session_name(session_name)

    pane_target = sessions_pane_retire._mux_qualified_pane_target(
        pane_id, mux_bin, session_name=session_name,
    )
    if not pane_target:
        return False
    # pane_target is "<session_target>:<window_index>.<pane_index>"; the
    # window-select target is the same string minus the ".<pane_index>" tail.
    window_target = pane_target.rsplit(".", 1)[0]
    window_index = window_target.rsplit(":", 1)[1]
    session_target = _mux_named_session_target(session_name, mux_bin)

    def _current_window_index() -> str | None:
        try:
            result = subprocess.run(
                [mux_bin, "display-message", "-p", "-t", session_target, "#{window_index}"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode != 0:
                return None
            return result.stdout.strip() or None
        except (OSError, subprocess.TimeoutExpired):
            return None

    if _current_window_index() == window_index:
        return True
    try:
        result = subprocess.run(
            [mux_bin, "select-window", "-t", window_target],
            capture_output=True,
            timeout=5,
        )
        if result.returncode != 0:
            return False
    except (OSError, subprocess.TimeoutExpired):
        return False
    return _current_window_index() == window_index


def mux_binding_for_session(
    session_id: str,
    *,
    mux: str | None = None,
    expected_session_name: str | None = None,
    include_incarnation: bool = False,
    _snapshot: tuple[dict[int, dict[str, Any]], list[str]] | None = None,
) -> dict[str, Any] | None:
    """Recover a session's mux/worktree identity from its live lock process.

    Random-access the exact session directory from the sessionStart payload,
    read Copilot's authoritative ``inuse.<pid>.lock``, then match that live
    process's ancestry against mux pane roots. The owning ``wt-<id>`` session
    yields both the worktree and exact pane without trusting an incidental cwd
    or sweeping historical session state. ``include_incarnation`` adds the live
    mux object's token from that same observation for hosting corroboration.
    """
    import subprocess

    if (
        not session_id
        or session_id in (".", "..")
        or "/" in session_id
        or "\\" in session_id
    ):
        return None
    entry = _session_state_dir() / session_id
    if not entry.is_dir():
        return None

    from . import locks, reclaim

    live_pid_start_times: dict[int, str] = {}
    try:
        for lock_file in entry.glob("inuse.*.lock"):
            parts = lock_file.stem.split(".")
            if len(parts) < 2:
                continue
            try:
                pid = int(parts[1])
            except ValueError:
                continue
            start_time = locks.process_start_time(pid)
            if (
                start_time
                and _call_is_copilot_process(pid, lock_path=lock_file)
                and locks.process_start_time(pid) == start_time
            ):
                live_pid_start_times[pid] = start_time
    except OSError:
        return None
    if not live_pid_start_times:
        return None

    table = _snapshot[0] if _snapshot is not None else reclaim.build_process_table()
    if not table:
        return None
    mux_bin = _mux_bin(mux)

    # Prefer the lock PID that is actually an ancestor of this sessionStart hook
    # process. This rejects a stale lock whose PID was reused by another live
    # Copilot before falling back to the lock's ordinary process validation.
    own_ancestry: set[int] = set()
    seen: set[int] = set()
    cur = os.getpid()
    while cur in table and cur not in seen and len(seen) < 64:
        seen.add(cur)
        own_ancestry.add(cur)
        cur = table[cur]["ppid"]
    live_pids = list(live_pid_start_times)
    owned_pids = [pid for pid in live_pids if pid in own_ancestry]
    if owned_pids:
        live_pids = owned_pids

    ancestry_by_pid: dict[int, set[int]] = {}
    for pid in live_pids:
        ancestry: set[int] = set()
        seen = set()
        cur = pid
        while cur in table and cur not in seen and len(seen) < 64:
            seen.add(cur)
            ancestry.add(cur)
            parent = table[cur]["ppid"]
            if _is_psmux(mux_bin) and platform.system() == "Windows":
                child_started = _windows_process_start_time(cur)
                parent_started = _windows_process_start_time(parent)
                # Windows retains a creator PID after that process exits. If the
                # PID was reused, the apparent parent can be newer than its
                # child; reject that dangling edge instead of mis-binding.
                if (
                    child_started is None
                    or parent_started is None
                    or parent_started > child_started
                ):
                    break
            cur = parent
        ancestry_by_pid[pid] = ancestry

    pane_format = "#{session_name}|#{pane_id}|#{pane_pid}"
    if include_incarnation:
        pane_format += "|#{session_id}:#{session_created}"
    if _snapshot is None:
        try:
            result = subprocess.run(
                [mux_bin, "list-panes", "-a", "-F", pane_format],
                capture_output=True, text=True, timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        pane_lines = result.stdout.splitlines()
    else:
        pane_lines = _snapshot[1]

    matches: dict[tuple[str, str, int, int], dict[str, Any]] = {}
    for line in pane_lines:
        fields = line.strip().split("|")
        if len(fields) != (4 if include_incarnation else 3):
            continue
        session_name, pane_id, pane_pid_raw = fields[:3]
        if include_incarnation:
            object_id, _, created = fields[3].rpartition(":")
            if not object_id or not created.isdecimal():
                continue
        session_is_allowed = (
            session_name == expected_session_name
            if expected_session_name
            else session_name.startswith("wt-")
        )
        if not session_is_allowed or not pane_id:
            continue
        try:
            pane_pid = int(pane_pid_raw)
        except ValueError:
            continue
        for copilot_pid, ancestry in ancestry_by_pid.items():
            if pane_pid not in ancestry:
                continue
            copilot_start_time = live_pid_start_times[copilot_pid]
            if locks.process_start_time(copilot_pid) != copilot_start_time:
                continue
            key = (session_name, pane_id, pane_pid, copilot_pid)
            matches[key] = {
                "worktree_id": worktree_id_from_mux_session(session_name),
                "session_name": session_name,
                "pane_id": pane_id,
                "pane_pid": pane_pid,
                "pane_start_time": locks.process_start_time(pane_pid),
                "copilot_pid": copilot_pid,
                "copilot_start_time": copilot_start_time,
            }
            if include_incarnation:
                matches[key]["session_incarnation"] = fields[3]

    return next(iter(matches.values())) if len(matches) == 1 else None


def _windows_process_start_time(pid: int) -> int | None:
    """Return a Windows process creation FILETIME, or ``None`` on failure."""
    if pid <= 0:
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = _get_kernel32()
    process_query_limited_information = 0x1000
    handle = kernel32.OpenProcess(
        process_query_limited_information, False, pid
    )
    if not handle:
        return None
    try:
        created = wintypes.FILETIME()
        exited = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            return None
        return (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
    finally:
        kernel32.CloseHandle(handle)


def mux_new_window(
    worktree_id: str,
    work_dir: str,
    cmd: list[str],
    env: dict[str, str] | None = None,
    *,
    mux: str | None = None,
    initial_prompt: str | None = None,
    prompt_receipt_timeout: float = 8.0,
    prompt_startup_grace: float = 3.5,
    session_name: str | None = None,
) -> dict[str, Any]:
    """Open + select a new window in a mux session running ``cmd``.

    ``new-window`` selects the new window by default (no ``-d``), so the
    operator is cut over to the successor immediately. Returns
    ``{ok, new_pane, error}``.
    """
    import secrets
    import subprocess
    import time

    receipt_token = secrets.token_hex(16) if initial_prompt is not None else None
    receipt_path = (
        _initial_prompt_receipt_path(receipt_token) if receipt_token else None
    )
    if receipt_path:
        receipt_path.unlink(missing_ok=True)
    argv: list[str] = []
    try:
        argv = build_mux_new_window_argv(
            worktree_id,
            mux_creation.pane_work_dir(work_dir),
            cmd,
            env,
            mux=mux,
            initial_prompt=initial_prompt,
            prompt_receipt=str(receipt_path) if receipt_path else None,
            session_name=session_name,
        )
        r = mux_creation.run(argv)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
        if not isinstance(e, subprocess.TimeoutExpired):
            cleanup_mux_pane_args(argv)
        return {"ok": False, "new_pane": None, "error": str(e)}
    if r.returncode != 0:
        cleanup_mux_pane_args(argv)
        return {
            "ok": False, "new_pane": None,
            "error": r.stderr.strip() or f"exit {r.returncode}",
        }
    new_pane = r.stdout.strip() or None
    # Stage 2 (mux_session_assigned): fired here, right after the mux
    # subprocess call succeeds -- not after the seed/prompt-receipt wait
    # below, which is a distinct concern (Copilot readiness, not pane
    # creation). The ordinary-launch path emits mux_attached separately.
    activity.log_event(
        "mux_session_assigned", worktree_id=worktree_id, new_pane=new_pane,
        method="mux_new_window",
    )
    prompt_received = initial_prompt is None
    prompt_status = None
    resolved_session_name = session_name or mux_session_name(worktree_id)
    if receipt_path:
        deadline = time.monotonic() + prompt_receipt_timeout
        while time.monotonic() < deadline:
            if receipt_path.exists():
                try:
                    candidate = receipt_path.read_text("utf-8").strip()
                except OSError:
                    candidate = ""
                if candidate == "launching" or candidate.startswith("failed:"):
                    prompt_status = candidate
                    break
            time.sleep(0.05)
        if prompt_status == "launching":
            startup_deadline = time.monotonic() + prompt_startup_grace
            mux_bin = _mux_bin(mux)
            while time.monotonic() < startup_deadline:
                try:
                    prompt_status = receipt_path.read_text("utf-8").strip()
                except OSError:
                    prompt_status = None
                if prompt_status != "launching":
                    break
                if not new_pane or not _mux_pane_alive(
                    new_pane, mux_bin, resolved_session_name,
                ):
                    prompt_status = "failed:pane-exited"
                    break
                time.sleep(0.05)
            prompt_received = bool(
                prompt_status == "launching"
                and new_pane
                and _mux_pane_alive(new_pane, mux_bin, resolved_session_name)
            )
            if prompt_status == "launching" and not prompt_received:
                prompt_status = "failed:pane-exited"
        receipt_path.unlink(missing_ok=True)
        if not prompt_received:
            # Snapshot at the failure boundary, not immediately after new-window:
            # the wrapper starts Copilot after writing its provisional receipt,
            # so only the late tree is guaranteed to include the real child.
            process_tree = _mux_pane_process_tree(
                new_pane, mux=mux, session_name=resolved_session_name,
            )
            cleanup = _retire_failed_successor(
                new_pane, process_tree, mux=mux, mux_session=resolved_session_name,
            )
            return {
                "ok": False,
                "new_pane": new_pane,
                "prompt_received": False,
                "prompt_status": prompt_status,
                "cleanup": cleanup,
                "error": (
                    "successor did not confirm a stable native interactive "
                    f"prompt launch (status: {prompt_status or 'no-receipt'})"
                ),
            }
    return {
        "ok": True, "new_pane": new_pane, "prompt_received": prompt_received,
        "prompt_status": prompt_status, "error": None,
    }
