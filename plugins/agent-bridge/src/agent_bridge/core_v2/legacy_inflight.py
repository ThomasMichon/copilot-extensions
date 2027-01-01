"""Observable, reconcilable in-flight legacy session starts behind ``CoreV2SessionFacade``."""

from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from agent_bridge.caller_session import normalize_caller_session_id
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

if TYPE_CHECKING:
    from .facade import CoreV2SessionFacade

_RECENT_OUTCOME_TTL_S = 300.0
_MAX_RECENT_OUTCOMES = 64


class _DelegateToLegacy:
    """Sentinel indicating ``resume_session`` should fall through to ``_legacy``."""


DELEGATE_TO_LEGACY = _DelegateToLegacy()


@dataclass
class InFlightLegacyStart:
    """Tracks one workspace-guarded legacy start across preflight, launch, and teardown."""

    session_id: str
    ws_key: tuple[str, ...]
    placeholder: Any
    task: asyncio.Task[Any] | None
    done: asyncio.Event
    cancel_requested: bool = False
    cancel_sent: bool = False
    cancel_observed: bool = False
    end_force: bool = False
    end_task: asyncio.Task[None] | None = None
    outcome: str = "in_flight"
    error_detail: str | None = None


@dataclass(frozen=True)
class RecentLegacyOutcome:
    """Short-lived startup outcome for late same-session resume reconciliation."""

    session_id: str
    outcome: str
    error_detail: str | None
    settled_at: float
    had_legacy_session: bool


def _in_flight_map(facade: CoreV2SessionFacade) -> dict[str, InFlightLegacyStart]:
    table = facade.__dict__.get("_in_flight_legacy_starts")
    if not isinstance(table, dict):
        table = {}
        facade.__dict__["_in_flight_legacy_starts"] = table
    return table


def _recent_outcomes_map(facade: CoreV2SessionFacade) -> dict[str, RecentLegacyOutcome]:
    table = facade.__dict__.get("_recent_legacy_outcomes")
    if not isinstance(table, dict):
        table = {}
        facade.__dict__["_recent_legacy_outcomes"] = table
    return table


def _prune_recent_outcomes(
    outcomes: dict[str, RecentLegacyOutcome], *, now: float | None = None,
) -> None:
    cutoff = (time.monotonic() if now is None else now) - _RECENT_OUTCOME_TTL_S
    expired = [sid for sid, rec in outcomes.items() if rec.settled_at < cutoff]
    for sid in expired:
        outcomes.pop(sid, None)
    while len(outcomes) > _MAX_RECENT_OUTCOMES:
        oldest_sid = min(outcomes, key=lambda key: outcomes[key].settled_at)
        outcomes.pop(oldest_sid, None)


def _record_recent_outcome(
    facade: CoreV2SessionFacade,
    entry: InFlightLegacyStart,
    *,
    had_legacy_session: bool,
) -> None:
    outcomes = _recent_outcomes_map(facade)
    now = time.monotonic()
    outcomes[entry.session_id] = RecentLegacyOutcome(
        session_id=entry.session_id,
        outcome=entry.outcome,
        error_detail=entry.error_detail,
        settled_at=now,
        had_legacy_session=had_legacy_session,
    )
    _prune_recent_outcomes(outcomes, now=now)


def _release_reservation(facade: CoreV2SessionFacade, entry: InFlightLegacyStart) -> None:
    if facade._reserved_ws_keys.get(entry.ws_key) == entry.session_id:
        facade._reserved_ws_keys.pop(entry.ws_key, None)
    in_flight = _in_flight_map(facade)
    if in_flight.get(entry.session_id) is entry:
        in_flight.pop(entry.session_id, None)


def _bind_legacy_session_id(
    legacy_start_fn: Any,
    legacy_kwargs: dict[str, Any],
    *,
    reserved_sid: str | None,
    explicit_session_id: str | None,
) -> None:
    """Pass canonical session identity via ``creation_session_id`` (or legacy test ``session_id``)."""
    params = inspect.signature(legacy_start_fn).parameters
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    if reserved_sid is not None:
        if "creation_session_id" in params:
            legacy_kwargs["creation_session_id"] = reserved_sid
            legacy_kwargs.pop("session_id", None)
        elif "session_id" in params:
            legacy_kwargs["session_id"] = reserved_sid
        else:
            legacy_kwargs["creation_session_id"] = reserved_sid
            if explicit_session_id is not None:
                legacy_kwargs["session_id"] = reserved_sid
        return
    if explicit_session_id is not None:
        if "session_id" in params or has_var_kw:
            legacy_kwargs["session_id"] = explicit_session_id
        elif "creation_session_id" in params and "creation_session_id" not in legacy_kwargs:
            legacy_kwargs["creation_session_id"] = explicit_session_id


def _explicit_in_flight_ids(facade: CoreV2SessionFacade) -> set[str]:
    table = facade.__dict__.get("_in_flight_explicit_legacy_ids")
    if not isinstance(table, set):
        table = set()
        facade.__dict__["_in_flight_explicit_legacy_ids"] = table
    return table


def _session_id_occupied(facade: CoreV2SessionFacade, sid: str) -> bool:
    return (
        sid in _in_flight_map(facade)
        or sid in _explicit_in_flight_ids(facade)
        or facade._registry.get(sid) is not None
        or facade._legacy.get_session(sid) is not None
    )


def _has_retained_remote_fence(facade: CoreV2SessionFacade, sid: str) -> bool:
    """Return True only when a non-active (e.g. FAILED) legacy session retains a remote fence."""
    from agent_bridge.session_manager import _ACTIVE_STATES

    sess = facade._legacy.get_session(sid)
    if sess is None or getattr(sess, "status", None) in _ACTIVE_STATES:
        return False
    container = getattr(getattr(sess, "target", None), "container", None)
    return bool(
        sid in getattr(facade._legacy, "_container_lock_sessions", ())
        or sid in getattr(facade._legacy, "_remote_recovery_inconclusive", ())
        or (isinstance(container, dict) and container.get("launch_pending_session_id") == sid)
    )


async def start_legacy_session(
    facade: CoreV2SessionFacade,
    target: SpawnTarget | None,
    *,
    agent_name: str | None,
    caller_id: str | None,
    caller_session_id: str | None,
    permission_callback: Any | None,
    mcp_servers: list[dict[str, Any]] | None,
    copilot_args: list[str] | None,
    env_overrides: dict[str, str] | None,
    caller_owner_ref: str | None,
    model: str | None,
    effort: str | None,
    session_id: str | None,
    cwd: str | None,
    extra_kwargs: dict[str, Any],
) -> Any:
    """Delegate a session start to ``_legacy`` with canonical, observable workspace reservation."""
    from agent_bridge.session_manager import (
        Session,
        SessionConflictError,
        _generate_name,
        _workspace_key,
    )

    legacy_kwargs: dict[str, Any] = dict(extra_kwargs)
    if agent_name is not None:
        legacy_kwargs["agent_name"] = agent_name
    if caller_id is not None:
        legacy_kwargs["caller_id"] = caller_id
    if caller_session_id is not None:
        legacy_kwargs["caller_session_id"] = caller_session_id
    if permission_callback is not None:
        legacy_kwargs["permission_callback"] = permission_callback
    if mcp_servers is not None:
        legacy_kwargs["mcp_servers"] = mcp_servers
    if copilot_args is not None:
        legacy_kwargs["copilot_args"] = copilot_args
    if env_overrides is not None:
        legacy_kwargs["env_overrides"] = env_overrides
    if caller_owner_ref is not None:
        legacy_kwargs["caller_owner_ref"] = caller_owner_ref
    if model is not None:
        legacy_kwargs["model"] = model
    if effort is not None:
        legacy_kwargs["effort"] = effort
    if cwd is not None:
        legacy_kwargs["cwd"] = cwd

    raw_creation_sid = extra_kwargs.get("creation_session_id")
    explicit_sid = (
        raw_creation_sid
        if isinstance(raw_creation_sid, str) and raw_creation_sid
        else (session_id if isinstance(session_id, str) and session_id else None)
    )
    if explicit_sid is not None and (
        explicit_sid in _in_flight_map(facade)
        or explicit_sid in _explicit_in_flight_ids(facade)
        or facade._registry.get(explicit_sid) is not None
        or explicit_sid in facade._reserved_ws_keys.values()
    ):
        raise ValueError(
            f"Session {explicit_sid!r} already exists or is starting; reconcile its original start"
        )

    replace_session_id = extra_kwargs.get("replace_session_id")
    ws_key_leg = (
        _workspace_key(agent_name, target, caller_id) if target is not None else None
    )
    if ws_key_leg is None:
        _bind_legacy_session_id(
            facade._legacy.start_session,
            legacy_kwargs,
            reserved_sid=None,
            explicit_session_id=session_id,
        )
        explicit_set = _explicit_in_flight_ids(facade)
        if explicit_sid is not None:
            explicit_set.add(explicit_sid)
        try:
            if target is not None:
                return await facade._legacy.start_session(target, **legacy_kwargs)
            return await facade._legacy.start_session(**legacy_kwargs)
        finally:
            if explicit_sid is not None:
                explicit_set.discard(explicit_sid)

    if explicit_sid is not None and _session_id_occupied(facade, explicit_sid):
        raise ValueError(
            f"Session {explicit_sid!r} already exists or is starting; reconcile its original start"
        )

    conflict = facade._find_active_ws_conflict(ws_key_leg, include_legacy=True)
    if conflict is not None:
        ex_sid, ex_status, ex_acp, in_flight_flag = conflict
        if (
            not in_flight_flag
            and ex_status == SessionStatus.STOPPED
            and not ex_acp
            and ex_sid != replace_session_id
        ):
            await facade.end_session(ex_sid, force=True)
            conflict = facade._find_active_ws_conflict(ws_key_leg, include_legacy=True)
    if conflict is not None:
        ex_sid, _ex_status, _ex_acp, in_flight_flag = conflict
        if in_flight_flag or ex_sid != replace_session_id:
            raise SessionConflictError(
                agent_name=agent_name or "",
                existing_session_id=ex_sid,
            )

    reserved_sid = explicit_sid or str(uuid.uuid4())[:12]
    if _session_id_occupied(facade, reserved_sid):
        raise ValueError(
            f"Session {reserved_sid!r} already exists or is starting; reconcile its original start"
        )

    _bind_legacy_session_id(
        facade._legacy.start_session,
        legacy_kwargs,
        reserved_sid=reserved_sid,
        explicit_session_id=session_id,
    )
    assert target is not None
    placeholder = Session(
        reserved_sid,
        _generate_name(),
        target,
        agent_name,
        caller_id=caller_id,
        caller_session_id=normalize_caller_session_id(caller_session_id),
        preserve_target=True,
    )
    placeholder.status = SessionStatus.STARTING
    entry = InFlightLegacyStart(
        session_id=reserved_sid,
        ws_key=ws_key_leg,
        placeholder=placeholder,
        task=asyncio.current_task(),
        done=asyncio.Event(),
    )
    in_flight = _in_flight_map(facade)
    _recent_outcomes_map(facade).pop(reserved_sid, None)
    facade._reserved_ws_keys[ws_key_leg] = reserved_sid
    in_flight[reserved_sid] = entry
    try:
        result = await facade._legacy.start_session(target, **legacy_kwargs)
        if getattr(result, "status", None) == SessionStatus.FAILED:
            entry.outcome = "failed"
            entry.error_detail = "session entered failed state during startup"
        else:
            entry.outcome = "succeeded"
        return result
    except asyncio.CancelledError:
        entry.cancel_observed = True
        entry.outcome = "cancelled"
        entry.error_detail = "session start was cancelled"
        raise
    except Exception as exc:
        entry.outcome = "failed"
        entry.error_detail = str(exc) or type(exc).__name__
        raise
    finally:
        entry.task = None
        had_legacy = facade._legacy.get_session(reserved_sid) is not None
        _record_recent_outcome(facade, entry, had_legacy_session=had_legacy)
        if not entry.cancel_requested and not _has_retained_remote_fence(facade, reserved_sid):
            _release_reservation(facade, entry)
        entry.done.set()


def get_in_flight_legacy_session(facade: CoreV2SessionFacade, session_id: str) -> Any:
    """Return the observable ``STARTING`` placeholder when preflight has not registered yet."""
    entry = _in_flight_map(facade).get(session_id)
    if entry is None or entry.done.is_set():
        return None
    return entry.placeholder


def has_in_flight_legacy_session(facade: CoreV2SessionFacade, session_id: str) -> bool:
    """Return whether ``session_id`` is currently reserved by an in-flight legacy start."""
    return session_id in _in_flight_map(facade) or session_id in _explicit_in_flight_ids(facade)


def list_in_flight_legacy_sessions(
    facade: CoreV2SessionFacade, existing_ids: set[str],
) -> list[Any]:
    """Return observable placeholders for active pre-registration legacy starts."""
    return [
        entry.placeholder
        for entry in _in_flight_map(facade).values()
        if not entry.done.is_set() and entry.session_id not in existing_ids
    ]


def in_flight_legacy_session_ids(facade: CoreV2SessionFacade) -> list[str]:
    """Return session IDs with an actively running legacy startup or teardown task."""
    active: list[str] = []
    for entry in _in_flight_map(facade).values():
        if not entry.done.is_set() or (entry.end_task is not None and not entry.end_task.done()):
            active.append(entry.session_id)
    return active


async def refresh_legacy_drain_result(
    legacy_drain: Any,
    legacy_result: dict[str, Any],
    *,
    remaining_timeout: float,
    poll: float,
    force: bool,
    reason: str | None,
    source: str,
    exclude_session_id: str | None,
    gate_revision: int | None = None,
) -> tuple[dict[str, Any], Exception | None]:
    """Re-run legacy ``drain`` after an in-flight legacy start settles during the wait."""
    try:
        gate = (
            {"gate_revision": gate_revision}
            if gate_revision is not None and "gate_revision" in inspect.signature(legacy_drain).parameters else {}
        )
        raw_res = await legacy_drain(
            timeout=max(0.0, remaining_timeout),
            poll=poll,
            force=force,
            reason=reason,
            source=source,
            exclude_session_id=exclude_session_id,
            **gate,
        )
        if isinstance(raw_res, dict):
            return dict(raw_res), None
    except Exception as exc:
        return legacy_result, exc
    return legacy_result, None


def phase_a_input_reject_reason(facade: CoreV2SessionFacade, session_id: str) -> str | None:
    """Return a structured rejection code when an in-flight legacy start cannot accept input yet."""
    entry = _in_flight_map(facade).get(session_id)
    if entry is None:
        return None
    if entry.cancel_requested:
        return "session_teardown_active"
    if not entry.done.is_set() and facade._legacy.get_session(session_id) is None:
        return "session_starting"
    return None


def assert_not_starting_for_stop(facade: CoreV2SessionFacade, session_id: str) -> None:
    """Block ``stop_session`` while a workspace-guarded legacy start/teardown is unsettled."""
    entry = _in_flight_map(facade).get(session_id)
    if entry is None:
        return
    if not entry.done.is_set() or (entry.end_task is not None and not entry.end_task.done()):
        from agent_bridge.session_manager import SessionBusyError

        raise SessionBusyError(session_id, ["starting"])


async def end_in_flight_legacy_session(
    facade: CoreV2SessionFacade,
    session_id: str,
    *,
    force: bool = False,
) -> bool:
    """Single-owner teardown of an in-flight legacy start; returns True when handled."""
    entry = _in_flight_map(facade).get(session_id)
    if entry is None:
        return False
    if entry.task is asyncio.current_task():
        raise ValueError(f"Session {session_id} cannot end its own in-flight startup task")
    entry.cancel_requested = True
    entry.end_force = entry.end_force or force

    need_new_task = entry.end_task is None
    if not need_new_task and entry.end_task is not None and entry.end_task.done():
        need_new_task = entry.end_task.cancelled() or entry.end_task.exception() is not None

    if need_new_task:
        async def _run_teardown() -> None:
            from agent_bridge.session_manager import SessionBusyError

            teardown_succeeded = False
            was_settled = entry.done.is_set()
            try:
                if not entry.cancel_sent and entry.task is not None and not entry.task.done():
                    entry.cancel_sent = True
                    cancelling_fn = getattr(entry.task, "cancelling", None)
                    already_cancelling = entry.cancel_observed or (
                        callable(cancelling_fn) and int(cancelling_fn()) > 0
                    )
                    if not already_cancelling:
                        entry.task.cancel()
                await entry.done.wait()
                if facade._legacy.get_session(session_id) is not None:
                    await facade._legacy.end_session(session_id, force=entry.end_force)
                teardown_succeeded = True
            except SessionBusyError:
                if was_settled:
                    entry.cancel_requested = False
                raise
            finally:
                if teardown_succeeded or (
                    entry.done.is_set() and facade._legacy.get_session(session_id) is None
                ):
                    _release_reservation(facade, entry)

        entry.end_task = asyncio.create_task(_run_teardown())

    assert entry.end_task is not None
    await asyncio.shield(entry.end_task)
    return True


async def end_if_idle_in_flight_legacy_session(
    facade: CoreV2SessionFacade,
    session_id: str,
    *,
    force: bool = False,
    extra_busy_check: Any | None = None,
) -> bool:
    """Refuse non-forced ``end_session_if_idle`` for an in-flight start; release settled fences."""
    entry = _in_flight_map(facade).get(session_id)
    if entry is None:
        return False
    if force:
        return await end_in_flight_legacy_session(facade, session_id, force=True)
    if not entry.done.is_set() or (entry.end_task is not None and not entry.end_task.done()):
        raise ValueError(f"Session {session_id} is not idle")
    await facade._legacy.end_session_if_idle(
        session_id, force=False, extra_busy_check=extra_busy_check,
    )
    if facade._legacy.get_session(session_id) is None:
        _release_reservation(facade, entry)
    return True


async def _reconcile_live_legacy_session(
    facade: CoreV2SessionFacade,
    session_id: str,
    sess: Any,
    *,
    permission_callback: Any | None,
    drain: bool,
    allow_recreate: bool,
    owner_native_resume: bool,
    acquisition_launch: Any | None,
    recovery_operation: Any | None,
    worktree_writer: Any | None,
    model: str | None,
    effort: str | None,
) -> Any:
    """Return an already-live settled session after verifying legacy resume guards."""
    if any(
        value is not None
        for value in (worktree_writer, recovery_operation, acquisition_launch, model, effort)
    ) or owner_native_resume:
        return DELEGATE_TO_LEGACY

    from agent_bridge.queued_resume import is_session_stopping

    if is_session_stopping(sess):
        return DELEGATE_TO_LEGACY

    client = getattr(sess, "client", None)
    status = getattr(sess, "status", None)
    if status not in (SessionStatus.IDLE, SessionStatus.RUNNING) or not (
        client is not None and getattr(client, "is_running", False)
    ):
        return DELEGATE_TO_LEGACY

    import contextlib

    db = facade._legacy_db()
    hosting_fence: Any | None = None
    admission_ctx: Any = contextlib.nullcontext()
    if db is not None:
        from agent_bridge.cold_outages import recovery_admission

        admission_ctx = recovery_admission(facade._legacy, session_id)

    with admission_ctx:
        if db is not None:
            from agent_bridge.acquisition_gates import assert_resume_allowed
            from agent_bridge.acquisition_launch_owner import require_resume_owner
            from agent_bridge.hosting_policy import require_session_hosting
            from agent_bridge.retained_session_recovery import require_resume

            require_resume(facade._legacy, sess)
            require_resume_owner(
                facade._legacy, sess, None, drain=drain, allow_recreate=allow_recreate,
            )
            assert_resume_allowed(db, sess)
            hosting_fence = await require_session_hosting(
                facade._legacy, sess, operation="resume", activate=True,
            )

        lifecycle_lock = getattr(sess, "_lifecycle_lock", None)

        def _verify_live() -> bool:
            if facade._is_draining():
                from agent_bridge.session_manager import DaemonDrainingError

                raise DaemonDrainingError("session")
            if is_session_stopping(sess):
                return False
            entry_now = _in_flight_map(facade).get(session_id)
            if entry_now is not None and entry_now.cancel_requested:
                raise ValueError(f"Session {session_id} is being ended; cannot resume")
            current_sess = facade._legacy.get_session(session_id)
            if current_sess is not sess:
                return False
            cur_client = getattr(sess, "client", None)
            return getattr(sess, "status", None) in (
                SessionStatus.IDLE,
                SessionStatus.RUNNING,
            ) and bool(cur_client is not None and getattr(cur_client, "is_running", False))

        if lifecycle_lock is not None:
            async with lifecycle_lock:
                if not _verify_live():
                    return DELEGATE_TO_LEGACY
                if hosting_fence is not None:
                    from agent_bridge.hosting_policy import require_session_hosting

                    await require_session_hosting(
                        facade._legacy, sess, operation="resume", fence=hosting_fence,
                    )
                if permission_callback is not None and sess.client is not None:
                    sess.client._on_permission = permission_callback
                    sess.client.auto_approve = False
        else:
            if not _verify_live():
                return DELEGATE_TO_LEGACY
            if hosting_fence is not None:
                from agent_bridge.hosting_policy import require_session_hosting

                await require_session_hosting(
                    facade._legacy, sess, operation="resume", fence=hosting_fence,
                )
            if permission_callback is not None and sess.client is not None:
                sess.client._on_permission = permission_callback
                sess.client.auto_approve = False

        if (
            drain
            and getattr(sess, "status", None) == SessionStatus.IDLE
            and db is not None
            and db.count_pending_prompts(session_id) > 0
        ):
            drain_fn = getattr(facade._legacy, "_drain_pending_prompts", None)
            if callable(drain_fn):
                await drain_fn(sess)
        return sess


async def resume_in_flight_legacy_session(
    facade: CoreV2SessionFacade,
    session_id: str,
    permission_callback: Any | None = None,
    *,
    drain: bool = True,
    allow_recreate: bool = False,
    owner_native_resume: bool = False,
    acquisition_launch: Any | None = None,
    recovery_operation: Any | None = None,
    worktree_writer: Any | None = None,
    model: str | None = None,
    effort: str | None = None,
) -> Any:
    """Reconcile same-session resume arriving before or right after a legacy start settles."""
    from agent_bridge.session_manager import DaemonDrainingError

    entry = _in_flight_map(facade).get(session_id)
    if entry is not None:
        if facade._is_draining():
            raise DaemonDrainingError("session")
        if entry.cancel_requested:
            raise ValueError(f"Session {session_id} is being ended; cannot resume")
        if not entry.done.is_set():
            await entry.done.wait()
        if facade._is_draining():
            raise DaemonDrainingError("session")
        if entry.cancel_requested:
            raise ValueError(f"Session {session_id} is being ended; cannot resume")
        sess = facade._legacy.get_session(session_id)
        if sess is None:
            detail = entry.error_detail or "no session created"
            raise ValueError(
                f"Session {session_id} did not complete startup ({entry.outcome}: {detail}); "
                "start a new session"
            )
        return await _reconcile_live_legacy_session(
            facade,
            session_id,
            sess,
            permission_callback=permission_callback,
            drain=drain,
            allow_recreate=allow_recreate,
            owner_native_resume=owner_native_resume,
            acquisition_launch=acquisition_launch,
            recovery_operation=recovery_operation,
            worktree_writer=worktree_writer,
            model=model,
            effort=effort,
        )

    outcomes = _recent_outcomes_map(facade)
    _prune_recent_outcomes(outcomes)
    recent = outcomes.get(session_id)
    if recent is None:
        return DELEGATE_TO_LEGACY
    if facade._is_draining():
        raise DaemonDrainingError("session")
    sess = facade._legacy.get_session(session_id)
    if sess is None:
        if not recent.had_legacy_session:
            detail = recent.error_detail or "no session created"
            raise ValueError(
                f"Session {session_id} did not complete startup ({recent.outcome}: {detail}); "
                "start a new session"
            )
        return DELEGATE_TO_LEGACY
    if recent.outcome != "succeeded":
        return DELEGATE_TO_LEGACY
    return await _reconcile_live_legacy_session(
        facade,
        session_id,
        sess,
        permission_callback=permission_callback,
        drain=drain,
        allow_recreate=allow_recreate,
        owner_native_resume=owner_native_resume,
        acquisition_launch=acquisition_launch,
        recovery_operation=recovery_operation,
        worktree_writer=worktree_writer,
        model=model,
        effort=effort,
    )
