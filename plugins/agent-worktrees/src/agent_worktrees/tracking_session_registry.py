from __future__ import annotations

import contextlib
import contextvars
import json
import os
import threading
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from .tracking_session_activations import source_end_authoritative

if TYPE_CHECKING:
    from . import tracking

#: A short deadline for the ``session_register`` verb's own daemon request
#: (default ``tracking_write.REQUEST_DEADLINE_S`` is 8s -- fine for an
#: explicit CLI command, never for a sessionStart hook, which must bound
#: worst-case added latency even when a resident daemon is technically
#: reachable but stalled/wedged; see ``register_session``'s own docstring).
_SESSION_REGISTER_REQUEST_DEADLINE_S = 1.5

#: Same rationale, for the symmetric sessionEnd hook's own ``session_deregister``
#: dispatch (see ``deregister_session``'s own docstring).
_SESSION_DEREGISTER_REQUEST_DEADLINE_S = 1.5


def _tracking() -> ModuleType:
    from . import tracking as tracking_mod

    return tracking_mod


def _ensure_activation_history(entry: tracking.SessionEntry) -> None:
    tracking = _tracking()
    if entry.activations or not entry.started_at:
        return
    entry.activations.append(
        tracking.SessionActivation(
            ordinal=1,
            started_at=entry.started_at,
            start_recorded_at=entry.started_at,
            start_source="legacy",
            ended_at=entry.ended_at,
            end_recorded_at=entry.ended_at,
            end_source="legacy" if entry.ended_at else None,
        )
    )


def _start_session_activation(
    entry: tracking.SessionEntry,
    *,
    event_at: str,
    recorded_at: str,
    source: str,
    source_identity: str | None = None,
) -> bool:
    tracking = _tracking()
    _ensure_activation_history(entry)
    if source_identity is None and (
        entry.pruned_sources or entry.source_history_saturated
        or any(item.source_identity is not None for item in entry.activations)
    ):
        return False
    latest = max(entry.activations, key=lambda item: item.ordinal, default=None)
    if latest is not None and latest.ended_at is None:
        same_source = latest.source_identity == source_identity
        if same_source and (
            latest.started_at == event_at or source in ("bind", "handoff", "reconciled")
        ):
            entry.ended_at = None
            return False
        inferred_end = event_at
        try:
            if datetime.fromisoformat(event_at) < datetime.fromisoformat(latest.started_at):
                inferred_end = recorded_at
        except (TypeError, ValueError):
            pass
        latest.ended_at = inferred_end
        latest.end_recorded_at = recorded_at
        latest.end_source = "inferred:next-start"
    ordinal = (latest.ordinal if latest is not None else 0) + 1
    reused_sources = [
        item for item in entry.activations
        if source_identity is not None and item.source_identity == source_identity
    ]
    for item in reused_sources:
        item.source_ambiguous = True
    entry.activations.append(
        tracking.SessionActivation(
            ordinal=ordinal,
            started_at=event_at,
            start_recorded_at=recorded_at,
            start_source=source,
            source_identity=source_identity,
            source_ambiguous=bool(reused_sources),
        )
    )
    if not entry.started_at:
        entry.started_at = event_at
    entry.ended_at = None
    return True


def _end_session_activation(
    entry: tracking.SessionEntry,
    *,
    event_at: str,
    recorded_at: str,
    source: str,
    source_identity: str | None = None,
    end_reason: str | None = None,
) -> bool:
    _ensure_activation_history(entry)
    latest = max(entry.activations, key=lambda item: item.ordinal, default=None)
    if source_identity is not None:
        if not source_end_authoritative(entry, source_identity):
            return False
        matches = [item for item in entry.activations if item.source_identity == source_identity]
        if len(matches) != 1 or matches[0].source_ambiguous:
            return False
        target = matches[0]
        if target.ended_at is not None and target.end_source != "inferred:next-start":
            return False
        target.ended_at = event_at
        target.end_recorded_at = recorded_at
        target.end_source = source
        target.end_reason = end_reason
        if target is latest:
            entry.ended_at = event_at
        return True
    if (
        entry.pruned_sources or entry.source_history_saturated
        or any(item.source_identity is not None for item in entry.activations)
    ):
        return False
    if latest is None:
        entry.ended_at = event_at
        return True
    if latest.ended_at is not None:
        return False
    latest.ended_at = event_at
    latest.end_recorded_at = recorded_at
    latest.end_source = source
    entry.ended_at = event_at
    return True


def seal_worktree_identity(
    record: tracking.WorktreeRecord | None,
) -> dict[str, Any]:
    tracking = _tracking()
    from . import sessions as _sessions

    result = {"sessions": 0, "titled": False}
    if record is None or not record.worktree_path:
        return result
    if not record.sessions:
        try:
            ids = _sessions.backfill_sessions([record]).get(record.worktree_id, [])
        except Exception:
            ids = []
        if ids:
            record.sessions = [tracking.SessionEntry(session_id=session_id, started_at="") for session_id in ids]
            result["sessions"] = len(ids)
    if not (record.title and record.title != "null"):
        summary = ""
        try:
            ctx = _sessions.scan_sessions_fast([record])
            summary = ctx.latest_summary.get(
                _sessions._normalize_path(record.worktree_path),
                "",
            )
        except Exception:
            summary = ""
        if summary and summary != "null":
            record.title = summary
            result["titled"] = True
    if result["sessions"] or result["titled"]:
        try:
            tracking.save_record(record)
        except Exception:
            pass
    return result


def register_session(
    worktree_id: str,
    session_id: str,
    pid: int | None = None,
    pane_id: str | None = None,
    *,
    started_at: str | None = None,
    source: str = "hook",
    recorded_at: str | None = None,
    handoff_token: str | None = None,
    candidate_token: str | None = None,
    initial_projection: bool = False,
    source_identity: str | None = None,
    request_deadline_s: float = _SESSION_REGISTER_REQUEST_DEADLINE_S,
) -> tracking.SessionHandoff | None:
    """Register (or reactivate) a Copilot session against a worktree.

    Dispatches the whole transaction through the ``session_register`` verb
    (daemon write path when reachable, else the identical logged in-process
    fallback -- ``agent-worktrees-authoritative-daemon`` effort, Phase 3;
    see ``tracking_session_registration_write.py``'s own module docstring
    for the full design rationale). The default protects the sessionStart
    hook; explicit CLI callers can select the existing normal tracking-write
    request budget through ``request_deadline_s``. The hook default bounds
    latency two ways rather than one (2026-09-27 PR review
    finding): ``boot_wait_s=0`` never spin-waits for a cold daemon boot (an
    already-warm daemon is dialed immediately; a cold/unreachable one falls
    straight through to the same code with no added wait, matching this
    function's pre-migration latency exactly) -- but that alone does not
    bound a *reachable-but-stalled* daemon, which would otherwise still
    block for the module's default ``REQUEST_DEADLINE_S`` (8s, ~9s
    including the socket timeout) before raising. ``_SESSION_REGISTER_REQUEST_DEADLINE_S``
    caps that same case at a small fraction of that, since this verb's own
    work is simple file I/O expected to complete in milliseconds, not
    seconds, on a healthy daemon. Re-raises ``tracking.SessionLifecycleError``
    for a lifecycle rejection, matching the pre-migration contract of
    letting it propagate synchronously to every existing caller's own
    broad exception handling; ``tracking_write.AmbiguousWriteOutcome`` is
    left to propagate the same way -- a genuinely stalled/wedged daemon
    now surfaces as a bounded, fast registration failure instead of a
    ~9-second hang, rather than being silently retried (unsafe -- see
    ``AmbiguousWriteOutcome``'s own docstring).
    """
    tracking = _tracking()
    yaml_path = tracking._owning_tracking_dir(worktree_id) / f"{worktree_id}.yaml"
    if not yaml_path.exists():
        return None
    from . import locks as _locks
    from . import status_monitor_runtime as _smr
    from . import tracking_write

    result = tracking_write.dispatch(
        "session_register",
        {
            "worktree_id": worktree_id,
            "yaml_path": str(yaml_path),
            "session_id": session_id,
            "pid": pid,
            "pane_id": pane_id,
            "started_at": started_at,
            "source": source,
            "recorded_at": recorded_at,
            "handoff_token": handoff_token,
            "candidate_token": candidate_token,
            "initial_projection": initial_projection,
            "source_identity": source_identity,
        },
        read_lock_data=lambda: _locks.read_lock(_smr._monitor_lock_path()),
        ensure_monitor=(
            _smr._ensure_status_monitor if _smr._status_monitor_enabled() else None
        ),
        boot_wait_s=0.0,
        request_deadline_s=request_deadline_s,
        min_version=3,
    )
    if result.get("error") in ("lifecycle", "execution_space"):
        raise tracking.SessionLifecycleError(result["message"])
    linked = result.get("linked_handoff")
    return tracking.SessionHandoff(**linked) if linked else None


def _record_has_open_session(record: tracking.WorktreeRecord) -> bool:
    return any(entry.ended_at is None for entry in record.sessions or [])


def stop_fsmonitor_daemon(worktree_path: str) -> None:
    from . import git_ops

    if not worktree_path or not os.path.isdir(worktree_path):
        return
    try:
        git_ops.git(
            "fsmonitor--daemon",
            "stop",
            cwd=worktree_path,
            check=False,
            capture=True,
            timeout=5,
        )
    except Exception:
        pass


_REPO_FRESHNESS_FILENAME = "repo-freshness.json"
# Must exceed the resident monitor's per-repo sweep cooldown
# (`session_catalog._REPO_FRESHNESS_SWEEP_COOLDOWN_S`, 300s): after its
# cooldown the sweep re-checks whenever its bounded record scan revisits an
# active record of the repo, and fetches once the ledger lapses, so an active
# repo is stale only until that revisit. It only ever confirms
# `upstream_containment`; destructive dispositions also need fresh claims.
REPO_FRESHNESS_MAX_AGE_S = 360.0


def _repo_freshness_path() -> Path:
    from . import registry_paths

    return registry_paths.registry_path(_REPO_FRESHNESS_FILENAME)


_REPO_FRESHNESS_RACY_NS = 1_000_000_000
_repo_freshness_lock = threading.Lock()
_repo_freshness_cache: dict[
    str, tuple[tuple[int, int, int, int, int], dict[str, Any]]
] = {}
_REPO_FRESHNESS_SCOPE: contextvars.ContextVar[
    tuple[str, dict[str, Any], datetime, dict[tuple[str, float], bool]] | None
] = contextvars.ContextVar("worktrees_repo_freshness_scope", default=None)


def _clear_repo_freshness_cache() -> None:
    with _repo_freshness_lock:
        _repo_freshness_cache.clear()


@contextlib.contextmanager
def repo_freshness_scope() -> Iterator[None]:
    """Snapshot repo-freshness data once per materialization batch."""
    if _REPO_FRESHNESS_SCOPE.get() is not None:
        yield
        return
    try:
        path = _tracking()._repo_freshness_path()
        data = _read_repo_freshness_cached(path)
    except Exception:
        yield
        return
    token = _REPO_FRESHNESS_SCOPE.set((os.path.normcase(str(path)), data, datetime.now(), {}))
    try:
        yield
    finally:
        _REPO_FRESHNESS_SCOPE.reset(token)


def _repo_freshness_file_id(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return (st.st_ino, st.st_dev, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _read_repo_freshness_cached(path: Path) -> dict[str, Any]:
    cache_key = os.path.normcase(str(path))
    try:
        st = os.stat(path)
    except OSError:
        with _repo_freshness_lock:
            _repo_freshness_cache.pop(cache_key, None)
        return {}
    identity = _repo_freshness_file_id(st)
    settled = time.time_ns() - st.st_mtime_ns >= _REPO_FRESHNESS_RACY_NS
    if settled:
        with _repo_freshness_lock:
            hit = _repo_freshness_cache.get(cache_key)
            if hit is not None and hit[0] == identity:
                return hit[1]
    try:
        raw = json.loads(path.read_text("utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        with _repo_freshness_lock:
            _repo_freshness_cache.pop(cache_key, None)
        return {}
    data = raw if isinstance(raw, dict) else {}
    try:
        after = os.stat(path)
    except OSError:
        after = None
    if (
        after is not None
        and _repo_freshness_file_id(after) == identity
        and time.time_ns() - after.st_mtime_ns >= _REPO_FRESHNESS_RACY_NS
    ):
        with _repo_freshness_lock:
            if len(_repo_freshness_cache) >= 16 and cache_key not in _repo_freshness_cache:
                _repo_freshness_cache.clear()
            _repo_freshness_cache[cache_key] = (identity, data)
    else:
        with _repo_freshness_lock:
            _repo_freshness_cache.pop(cache_key, None)
    return data


def _load_repo_freshness(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text("utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def record_repo_fetch_confirmed(repo: str, *, at: str | None = None) -> None:
    tracking = _tracking()
    if not repo:
        return
    path = tracking._repo_freshness_path()
    try:
        with tracking._RecordLock(path, blocking=False) as lock:
            if not lock.acquired:
                return
            data = _load_repo_freshness(path)
            data[repo] = {"confirmed_at": at or tracking._now_iso()}
            tracking._atomic_write(path, json.dumps(data))
            with _repo_freshness_lock:
                _repo_freshness_cache.pop(os.path.normcase(str(path)), None)
    except Exception:
        pass


def repo_fetch_confirmed_at(repo: str) -> str | None:
    tracking = _tracking()
    if not repo:
        return None
    try:
        path = tracking._repo_freshness_path()
        scoped = _REPO_FRESHNESS_SCOPE.get()
        if scoped is not None and scoped[0] == os.path.normcase(str(path)):
            data = scoped[1]
        else:
            data = _read_repo_freshness_cached(path)
        entry = data.get(repo)
    except Exception:
        return None
    if not isinstance(entry, dict):
        return None
    value = entry.get("confirmed_at")
    return value if isinstance(value, str) else None


def is_repo_fetch_fresh(
    repo: str,
    *,
    max_age_seconds: float = REPO_FRESHNESS_MAX_AGE_S,
    now: str | None = None,
) -> bool:
    if not repo:
        return False
    scoped = _REPO_FRESHNESS_SCOPE.get() if now is None else None
    if scoped is not None:
        cache_key = (repo, max_age_seconds)
        cached = scoped[3].get(cache_key)
        if cached is not None:
            return cached
    confirmed_at = repo_fetch_confirmed_at(repo)
    if not confirmed_at:
        if scoped is not None:
            scoped[3][(repo, max_age_seconds)] = False
        return False
    try:
        confirmed_dt = datetime.strptime(confirmed_at, "%Y-%m-%dT%H:%M:%S")
        now_dt = (
            datetime.strptime(now, "%Y-%m-%dT%H:%M:%S")
            if now
            else (scoped[2] if scoped is not None else datetime.now())
        )
    except ValueError:
        return False
    fresh = (now_dt - confirmed_dt).total_seconds() <= max_age_seconds
    if scoped is not None:
        scoped[3][(repo, max_age_seconds)] = fresh
    return fresh


def deregister_session(
    worktree_id: str,
    session_id: str,
    *,
    ended_at: str | None = None,
    source: str = "hook",
    recorded_at: str | None = None,
    source_identity: str | None = None,
    end_reason: str | None = None,
) -> dict[str, Any] | None:
    """Mark a Copilot session as ended on a worktree.

    Dispatches through the ``session_deregister`` verb (daemon write path
    when reachable, else the identical logged in-process fallback --
    ``agent-worktrees-authoritative-daemon`` effort, Phase 3; see
    ``tracking_session_deregistration_write.py``'s own module docstring).
    Called from the sessionEnd hook, so this bounds latency exactly like
    ``register_session`` does (same review-established checklist): a
    cold/unreachable daemon never adds a boot-wait (``boot_wait_s=0``,
    ``ensure_monitor()`` still fires the non-blocking spawn for the next
    session), and a reachable-but-stalled one is bounded by a short
    request deadline rather than the module's default ~9s.

    Raises ``tracking.SessionLifecycleError`` on an ``execution_space``
    rejection, matching ``register_session``'s contract -- the caller must
    not treat a rejected deregistration as a silent success (a discarded
    result would let ``cmd_deregister_session`` fall through to an
    unrelated, unauthorized title write as if deregistration had actually
    happened).
    """
    tracking = _tracking()
    yaml_path = tracking._owning_tracking_dir(worktree_id) / f"{worktree_id}.yaml"
    if not yaml_path.exists():
        return None
    from . import locks as _locks
    from . import status_monitor_runtime as _smr
    from . import tracking_write

    result = tracking_write.dispatch(
        "session_deregister",
        {
            "worktree_id": worktree_id,
            "yaml_path": str(yaml_path),
            "session_id": session_id,
            "ended_at": ended_at,
            "source": source,
            "recorded_at": recorded_at,
            "source_identity": source_identity,
            "end_reason": end_reason,
        },
        read_lock_data=lambda: _locks.read_lock(_smr._monitor_lock_path()),
        ensure_monitor=(
            _smr._ensure_status_monitor if _smr._status_monitor_enabled() else None
        ),
        boot_wait_s=0.0,
        request_deadline_s=_SESSION_DEREGISTER_REQUEST_DEADLINE_S,
        min_version=3,
    )
    if result.get("error") in ("lifecycle", "execution_space"):
        raise tracking.SessionLifecycleError(result["message"])
    return result
