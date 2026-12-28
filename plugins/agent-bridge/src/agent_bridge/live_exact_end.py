"""Identity-bound end and stop for local represented CLI/mux sessions."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from typing import TYPE_CHECKING, Any, Literal, cast

from agent_procutil import spawn_in_kill_on_close_job
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from .db_core import live_session_is_fresh
from .live_exact_end_state import (
    active_live_subagents,
    clear_live_subagents,
    count_exact_pending_live_messages,
    get_live_session_exact,
    live_custody_and_inflight_check,
    live_end_fence_active,
    live_end_fence_scope,
    live_end_worktree_fence_active,
    live_inbox_custody_guard,
    live_registration_guard,
    retire_live_session_exact,
    transcript_busy_reason,
)
from .placement_locality import is_local_machine_name, sync_resolver_locality
from .represented_pending import represented_pending_events
from .result_snapshot import represented_tail
from .routes.live_session_shutdown import _emit_ended_and_drop
from .session_launch_lock import deadline_scope

if TYPE_CHECKING:
    from .db import Database

log = logging.getLogger("agent-bridge")

CAPABILITY = "live_exact_end"
STOP_CAPABILITY = "live_exact_stop"
_LIVE_END_TIMEOUT_SECONDS = 20.0
_SESSION_LOCKS: dict[str, asyncio.Lock] = {}
_WORKTREE_LOCKS: dict[str, asyncio.Lock] = {}

router = APIRouter(tags=["live-sessions"])


class LiveExactEndBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worktree_id: StrictStr = Field(
        min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
    )
    if_idle: StrictBool = False
    force: StrictBool = False
    dry_run: StrictBool = False


class LiveExactStopBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worktree_id: StrictStr = Field(
        min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
    )
    force: StrictBool = False
    dry_run: StrictBool = False


class LiveExactEndResult(BaseModel):
    session_id: str
    native_session_id: str
    worktree_id: str
    status: str = "ended"
    assignment_released: bool = True
    history_preserved: bool = True
    dry_run: bool = False
    would_end: bool | None = None
    already_gone: bool = False
    method: str | None = None


class LiveExactStopResult(BaseModel):
    session_id: str
    native_session_id: str
    worktree_id: str
    status: str = "stopped"
    host_reclaimed: bool = False
    history_preserved: bool = True
    dry_run: bool = False
    would_stop: bool | None = None
    already_gone: bool = False
    method: str | None = None


def _code(verb: Literal["end", "stop"], base: str) -> str:
    if verb == "stop" and base.startswith("native_end_"):
        return "native_stop_" + base[len("native_end_"):]
    return base


def _refuse(
    verb: Literal["end", "stop"],
    base_code: str,
    message: str,
    *,
    status: int = 409,
    extra: dict[str, Any] | None = None,
) -> HTTPException:
    detail: dict[str, Any] = {"code": _code(verb, base_code), "message": message}
    if extra:
        detail.update(extra)
    return HTTPException(status_code=status, detail=detail)


def _norm_path(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return os.path.normcase(os.path.realpath(raw))
    except OSError:
        return os.path.normcase(os.path.abspath(raw))


def _parse_venue(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def _check_managed_hosts(
    manager: Any, session_id: str, norm_cwd: str | None,
) -> str | None:
    host_index = getattr(manager, "_host_index", None)
    if host_index is None:
        return None
    try:
        hosts = host_index.locked_inventory()
    except Exception:
        return "Managed Session Host inventory is unavailable"
    for record in getattr(hosts, "records", ()):
        if not getattr(manager, "_rec_host_alive", lambda _r: False)(record):
            continue
        if record.session_id == session_id:
            return f"Managed Session Host owns {session_id}"
        rec_cwd = _norm_path((getattr(record, "extra", None) or {}).get("cwd"))
        if norm_cwd and rec_cwd and rec_cwd == norm_cwd:
            return f"Managed Session Host owns workspace {norm_cwd}"
    return None


def _observe_matching_standalone_hosts(
    session_id: str, norm_cwd: str | None,
) -> tuple[list[tuple[int, str]], bool]:
    """Return ``([(pid, birth), ...], observation_complete)`` for standalone Hosts."""
    from .session_host.registered_inventory import registered_hosts

    try:
        rows, evidence = registered_hosts()
    except Exception:
        return [], False
    matched: list[tuple[int, str]] = []
    for item in rows:
        reg = item.get("registration") if isinstance(item, dict) else None
        if not isinstance(reg, dict):
            continue
        reg_sid = reg.get("session_id")
        reg_cwd = _norm_path(reg.get("cwd"))
        if reg_sid == session_id or (norm_cwd and reg_cwd and reg_cwd == norm_cwd):
            pid = reg.get("host_pid")
            birth = reg.get("host_process_start_time")
            if isinstance(pid, int) and pid > 0 and isinstance(birth, str) and birth:
                matched.append((pid, birth))
    complete = isinstance(evidence, dict) and evidence.get("availability") == "available"
    return matched, complete


def _hosts_still_alive(hosts: list[tuple[int, str]]) -> bool:
    if not hosts:
        return False
    import psutil
    from agent_remote_driver.session_host.osutil import process_start_time

    for pid, birth in hosts:
        observed = process_start_time(pid)
        if observed == birth:
            return True
        if observed is not None:
            # Distinct birth token proves the original PID exited and was reused.
            continue
        # Unavailable birth token may indicate an observation error, not exit: fail closed.
        try:
            proc = psutil.Process(pid)
            if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                return True
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except (psutil.AccessDenied, psutil.Error, OSError):
            return True
    return False


async def _resolve_local_project(
    request: Request, worktree_id: str, row: dict[str, Any],
) -> str | None:
    repo = row.get("repo")
    if isinstance(repo, str) and repo.strip():
        return repo.strip()
    cache = getattr(request.app.state, "worktree_discovery_cache", None)
    resolver = getattr(request.app.state, "resolver", None)
    if cache is not None and resolver is not None:
        from .routes.worktree_probe import find_worktree_entry

        try:
            owner, _entry = await find_worktree_entry(worktree_id, resolver, cache=cache)
        except Exception:
            owner = None
        if owner and owner in getattr(resolver, "agents", {}):
            cfg = resolver.agents[owner]
            if not getattr(cfg, "host", None) and getattr(cfg, "project", None):
                return str(cfg.project)
    return None


from .live_exact_end_exec import (
    invoke_worktrees_end_session as _invoke_worktrees_end_session_impl,
    receiver_process_confirmed_gone as _receiver_process_confirmed_gone_impl,
)


async def _invoke_worktrees_end_session(
    *,
    project: str | None,
    worktree_id: str,
    session_id: str,
    dry_run: bool,
    force: bool,
    timeout: float,
    manager: Any = None,
    expected_pid: int | None = None,
    expected_started_at: float | None = None,
    absent_only: bool = False,
    known_aliases: tuple[str, ...] = (),
) -> dict[str, Any]:
    return await _invoke_worktrees_end_session_impl(
        project=project,
        worktree_id=worktree_id,
        session_id=session_id,
        dry_run=dry_run,
        force=force,
        timeout=timeout,
        manager=manager,
        spawner=spawn_in_kill_on_close_job,
        expected_pid=expected_pid,
        expected_started_at=expected_started_at,
        absent_only=absent_only,
        known_aliases=known_aliases,
    )


def _check_represented_busy_and_idle_sync(
    request: Request,
    db: Database,
    row: dict[str, Any],
    session_id: str,
    *,
    if_idle: bool,
    verb: Literal["end", "stop"],
    now: float,
    known_aliases: tuple[str, ...] = (),
) -> None:
    """Synchronous zero-await check of exact live row and represented obligations."""
    status = str(row.get("status") or "")
    if status != "live" or not live_session_is_fresh(row, now):
        raise _refuse(
            verb,
            "native_end_not_idle",
            f"Session {session_id} heartbeat is {status or 'stale'}; quiescence cannot be verified",
        )

    store = getattr(request.app.state, "live_event_store", None)
    event_log = store.get(session_id) if store is not None else None
    if active_live_subagents(session_id):
        raise _refuse(
            verb,
            "native_end_busy",
            f"Session {session_id} has active background sub-agent tasks",
        )
    if event_log is not None:
        if event_log.active_tool_call(include_nested=True) is not None:
            raise _refuse(
                verb,
                "native_end_busy",
                f"Session {session_id} has an in-flight tool call",
            )
        _cont, tail_events = represented_tail(event_log)
        if represented_pending_events(tail_events):
            raise _refuse(
                verb,
                "native_end_busy",
                f"Session {session_id} is awaiting pending interactive input or permission",
            )

    delivery_state = getattr(request.app.state, "live_delivery_state", None)
    if delivery_state is not None:
        obs = delivery_state.inspect(row)
        reasons = obs.get("reasons") if isinstance(obs, dict) else []
        if isinstance(reasons, list) and any(r in {"question", "permission"} for r in reasons):
            raise _refuse(
                verb,
                "native_end_busy",
                f"Session {session_id} has pending native question or permission input",
            )

    turn_state = row.get("turn_state")
    if turn_state == "running":
        raise _refuse(
            verb,
            "native_end_busy" if not if_idle else "native_end_not_idle",
            f"Session {session_id} has an active turn in progress",
        )

    if if_idle:
        if turn_state != "idle":
            raise _refuse(
                verb,
                "native_end_not_idle",
                f"Session {session_id} has not confirmed an idle turn boundary (turn_state={turn_state!r})",
            )
    if if_idle or verb == "stop":
        if count_exact_pending_live_messages(db, session_id, known_aliases=known_aliases) > 0:
            raise _refuse(
                verb,
                "native_end_pending_prompts",
                f"Session {session_id} has queued pending inbox prompts",
            )


async def _check_transcript_busy_async(
    session_id: str,
    *,
    verb: Literal["end", "stop"],
    deadline: float,
) -> None:
    """Offload streaming local transcript busyness check under the request deadline."""
    rem = deadline - asyncio.get_running_loop().time()
    if rem <= 0:
        raise _refuse(
            verb,
            "native_end_lifecycle_busy",
            f"Request deadline expired before transcript verification for {session_id}",
        )
    try:
        busy_transcript = await asyncio.wait_for(
            asyncio.to_thread(transcript_busy_reason, session_id),
            timeout=rem,
        )
    except (TimeoutError, asyncio.TimeoutError) as exc:
        raise _refuse(
            verb,
            "native_end_lifecycle_busy",
            f"Transcript verification timed out for {session_id}",
        ) from exc
    if busy_transcript is not None:
        raise _refuse(
            verb,
            "native_end_busy",
            f"Session {session_id} is busy ({busy_transcript})",
        )


async def _check_busy_and_idle(
    request: Request,
    db: Database,
    row: dict[str, Any],
    session_id: str,
    *,
    if_idle: bool,
    verb: Literal["end", "stop"],
    now: float,
    deadline: float,
    known_aliases: tuple[str, ...] = (),
) -> None:
    """Enforce live-use and ``--if-idle`` quiescence (busy/stale checks NEVER bypassed by force)."""
    _check_represented_busy_and_idle_sync(
        request, db, row, session_id, if_idle=if_idle, verb=verb, now=now,
        known_aliases=known_aliases,
    )
    await _check_transcript_busy_async(session_id, verb=verb, deadline=deadline)


def _receiver_process_confirmed_gone(
    pid: int | None, started_at: float | None,
) -> tuple[bool, str | None]:
    return _receiver_process_confirmed_gone_impl(pid, started_at)


async def _retire_live_exact(
    request: Request,
    session_id: str,
    *,
    worktree_id: str,
    if_idle: bool,
    force: bool,
    dry_run: bool,
    verb: Literal["end", "stop"],
) -> dict[str, Any]:
    db = cast("Database | None", getattr(request.app.state, "db", None))
    if db is None:
        raise HTTPException(status_code=503, detail="database not ready")
    manager = getattr(request.app.state, "session_manager", None)
    if manager is not None and getattr(manager, "is_draining", False):
        raise _refuse(verb, "native_end_owner_unavailable", "Bridge is draining", status=503)

    if manager is not None:
        manager._active_acquisitions = getattr(manager, "_active_acquisitions", 0) + 1
    try:
        return await _retire_live_exact_counted(
            request,
            db,
            manager,
            session_id,
            worktree_id=worktree_id,
            if_idle=if_idle,
            force=force,
            dry_run=dry_run,
            verb=verb,
        )
    finally:
        if manager is not None:
            manager._active_acquisitions = max(0, getattr(manager, "_active_acquisitions", 1) - 1)


async def _retire_live_exact_counted(
    request: Request,
    db: Database,
    manager: Any,
    session_id: str,
    *,
    worktree_id: str,
    if_idle: bool,
    force: bool,
    dry_run: bool,
    verb: Literal["end", "stop"],
) -> dict[str, Any]:
    from .routes import worktrees as wt_routes

    deadline = asyncio.get_running_loop().time() + _LIVE_END_TIMEOUT_SECONDS
    session_lock = _SESSION_LOCKS.setdefault(session_id, asyncio.Lock())
    # Share workspace acquisition serialization with worktree_native_resume so a resume
    # cannot launch the same native ID in the post-helper / pre-commit window.
    worktree_lock = wt_routes._fresh_start_locks.setdefault(worktree_id, asyncio.Lock())

    async with contextlib.AsyncExitStack() as stack:
        try:
            async with deadline_scope(deadline):
                await stack.enter_async_context(worktree_lock)
                await stack.enter_async_context(session_lock)
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise _refuse(
                verb,
                "native_end_lifecycle_busy",
                f"Session {session_id} or worktree {worktree_id} retirement is already in progress",
            ) from exc

        if live_end_fence_active(session_id) or live_end_worktree_fence_active(worktree_id):
            if not dry_run:
                from .live_exact_end_exec import settle_unresolved_cleanups

                rem = deadline - asyncio.get_running_loop().time()
                if rem <= 0:
                    raise _refuse(
                        verb,
                        "native_end_lifecycle_busy",
                        f"Request deadline expired while previous cleanup for {session_id} is still settling",
                    )
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(
                            settle_unresolved_cleanups, session_id=session_id, worktree_id=worktree_id,
                        ),
                        timeout=rem,
                    )
                except (TimeoutError, asyncio.TimeoutError) as exc:
                    raise _refuse(
                        verb,
                        "native_end_lifecycle_busy",
                        f"Timed out waiting for previous cleanup settlement on {session_id}",
                    ) from exc
            if live_end_fence_active(session_id) or live_end_worktree_fence_active(worktree_id):
                raise _refuse(
                    verb,
                    "native_end_lifecycle_busy",
                    f"Previous retirement cleanup for {session_id} or {worktree_id} is still settling",
                )

        known_aliases: tuple[str, ...] = ()
        if not dry_run:
            stack.enter_context(live_end_fence_scope(session_id, worktree_id))
            rem = deadline - asyncio.get_running_loop().time()
            if rem <= 0:
                raise _refuse(
                    verb,
                    "native_end_lifecycle_busy",
                    f"Request deadline expired before draining registrations for {session_id}",
                )

            # Drain any already-admitted registration write before reading the retirement snapshot.
            def _read_after_reg_drain(wait_s: float) -> tuple[dict[str, Any] | None, tuple[str, ...]]:
                with live_registration_guard(session_id, worktree_id, timeout=wait_s):
                    return (
                        get_live_session_exact(db, session_id),
                        tuple(db.live_session_aliases_to(session_id)),
                    )

            try:
                row, known_aliases = await asyncio.wait_for(
                    asyncio.to_thread(_read_after_reg_drain, rem),
                    timeout=rem,
                )
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise _refuse(
                    verb,
                    "native_end_lifecycle_busy",
                    f"Timed out waiting for registration guard on {session_id}",
                ) from exc
            if known_aliases:
                # Fence retained alias IDs too so an id-only heartbeat after graceful
                # deregistration deletes live_session_aliases cannot recreate a live row.
                stack.enter_context(
                    live_end_fence_scope(session_id, None, extra_session_ids=known_aliases),
                )
        else:
            row = get_live_session_exact(db, session_id)
            known_aliases = tuple(db.live_session_aliases_to(session_id))

        now = time.time()
        if row is None or str(row.get("status") or "") in {"expired", "taken-over"}:
            raise _refuse(
                verb,
                "native_end_unavailable",
                f"Exact live session {session_id} is not registered",
                status=404,
            )

        # Locality and exact workspace checks (NEVER bypassed by force).
        venue = _parse_venue(row.get("venue"))
        venue_kind = venue.get("kind")
        if isinstance(venue_kind, str) and venue_kind.strip() and venue_kind.strip().lower() != "local":
            raise _refuse(
                verb,
                "native_end_owner_unsupported",
                f"Remote-venue CLI session ({venue_kind}) is not supported for local exact {verb}",
            )
        local_host = sync_resolver_locality(db, getattr(request.app.state, "resolver", None))
        foreign_hosts = getattr(db, "_foreign_machine_keys", None)
        row_machine = row.get("machine")
        if local_host and isinstance(row_machine, str) and row_machine.strip():
            if not is_local_machine_name(
                row_machine,
                local_host,
                foreign_machines=foreign_hosts if isinstance(foreign_hosts, (set, frozenset)) else None,
            ):
                raise _refuse(
                    verb,
                    "native_end_owner_unsupported",
                    f"Session {session_id} belongs to remote machine {row_machine}",
                )

        if row.get("worktree_id") != worktree_id:
            raise _refuse(
                verb,
                "expected_native_mismatch",
                f"Registered session {session_id} does not belong to worktree {worktree_id}",
            )

        # Coordinate with inbox poll/begin custody writes after setting the fence
        # so any in-flight poll completes before custody is read, and later polls see the fence.
        async def _checked_custody_bounded(check_now: float) -> tuple[str | None, str | None, str | None]:
            wait_s = deadline - asyncio.get_running_loop().time()
            if wait_s <= 0:
                raise _refuse(
                    verb,
                    "native_end_lifecycle_busy",
                    f"Request deadline expired before checking custody for {session_id}",
                )

            def _read() -> tuple[str | None, str | None, str | None]:
                with live_inbox_custody_guard(session_id, timeout=wait_s):
                    return live_custody_and_inflight_check(
                        db, session_id, worktree_id, now=check_now, known_aliases=known_aliases,
                    )

            try:
                return await asyncio.wait_for(asyncio.to_thread(_read), timeout=wait_s)
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise _refuse(
                    verb,
                    "native_end_lifecycle_busy",
                    f"Timed out waiting for inbox custody guard on {session_id}",
                ) from exc

        custody_code, custody_msg, self_reservation_id = await _checked_custody_bounded(now)
        if custody_code is not None:
            raise _refuse(verb, custody_code, custody_msg or custody_code)

        norm_cwd = _norm_path(row.get("cwd"))
        if manager is not None:
            rem = deadline - asyncio.get_running_loop().time()
            if rem <= 0:
                raise _refuse(
                    verb,
                    "native_end_lifecycle_busy",
                    f"Request deadline expired before checking managed hosts for {session_id}",
                )
            try:
                managed_host_err = await asyncio.wait_for(
                    asyncio.to_thread(_check_managed_hosts, manager, session_id, norm_cwd),
                    timeout=rem,
                )
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise _refuse(
                    verb,
                    "native_end_lifecycle_busy",
                    f"Timed out checking managed host inventory for {session_id}",
                ) from exc
            if managed_host_err is not None:
                raise _refuse(verb, "native_end_custody_held", managed_host_err)

        await _check_busy_and_idle(
            request, db, row, session_id, if_idle=if_idle, verb=verb, now=now,
            deadline=deadline, known_aliases=known_aliases,
        )

        rem = deadline - asyncio.get_running_loop().time()
        if rem <= 0:
            raise _refuse(
                verb,
                "native_end_lifecycle_busy",
                f"Request deadline expired before observing standalone hosts for {session_id}",
            )
        try:
            standalone_hosts, host_obs_complete = await asyncio.wait_for(
                asyncio.to_thread(_observe_matching_standalone_hosts, session_id, norm_cwd),
                timeout=rem,
            )
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise _refuse(
                verb,
                "native_end_lifecycle_busy",
                f"Standalone host observation timed out for {session_id}",
            ) from exc

        rem = deadline - asyncio.get_running_loop().time()
        if rem <= 0:
            raise _refuse(
                verb,
                "native_end_lifecycle_busy",
                f"Request deadline expired before resolving project for {worktree_id}",
            )
        try:
            project = await asyncio.wait_for(
                _resolve_local_project(request, worktree_id, row),
                timeout=rem,
            )
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise _refuse(
                verb,
                "native_end_lifecycle_busy",
                f"Project discovery timed out for {worktree_id}",
            ) from exc

        row_pid = int(row["pid"]) if isinstance(row.get("pid"), int) else None
        row_started = (
            float(row["process_started_at"])
            if isinstance(row.get("process_started_at"), (int, float))
            else None
        )
        # Registration PID/start identify the extension host, not necessarily Copilot itself;
        # resolve the native Copilot ancestor process for the worktrees helper while keeping
        # row_pid/row_started for the DB commit check.
        helper_expected_pid: int | None = None
        helper_expected_started: float | None = None
        helper_absent_only = False
        if row_pid is not None and row_started is not None:
            from .live_delivery_state import local_copilot_process

            rem = deadline - asyncio.get_running_loop().time()
            if rem <= 0:
                raise _refuse(
                    verb,
                    "native_end_lifecycle_busy",
                    f"Request deadline expired before resolving Copilot process for {session_id}",
                )
            try:
                native_proc = await asyncio.wait_for(
                    asyncio.to_thread(local_copilot_process, row_pid, row_started),
                    timeout=rem,
                )
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise _refuse(
                    verb,
                    "native_end_lifecycle_busy",
                    f"Timed out resolving native Copilot process for {session_id}",
                ) from exc
            if native_proc is not None:
                helper_expected_pid = int(native_proc.pid)
                helper_expected_started = float(native_proc.started)
            else:
                # Registered extension-host/Copilot process could not be verified alive:
                # allow confirmed-absence cleanup ONLY, never signaling a replacement pane!
                helper_absent_only = True
        else:
            # Missing PID or process_started_at prevents verifying live process identity:
            # allow confirmed-absence cleanup ONLY, never signaling a replacement pane.
            helper_absent_only = True

        if helper_absent_only:
            rem = deadline - asyncio.get_running_loop().time()
            if rem <= 0:
                raise _refuse(
                    verb,
                    "native_end_lifecycle_busy",
                    f"Request deadline expired before confirming receiver exit for {session_id}",
                )
            try:
                receiver_gone, receiver_reason = await asyncio.wait_for(
                    asyncio.to_thread(_receiver_process_confirmed_gone, row_pid, row_started),
                    timeout=rem,
                )
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise _refuse(
                    verb,
                    "native_end_lifecycle_busy",
                    f"Timed out verifying receiver exit for {session_id}",
                ) from exc
            if not receiver_gone:
                raise _refuse(
                    verb,
                    "native_end_owner_unsupported",
                    receiver_reason
                    or f"Registered receiver process for {session_id} could not be confirmed exited",
                )

        # When standalone Host presence is live or unverified, run a read-only preflight
        # first so an absent-mux target refuses BEFORE any Stop marker or snapshot mutation.
        if not dry_run and (standalone_hosts or not host_obs_complete):
            rem = deadline - asyncio.get_running_loop().time()
            if rem <= 0:
                raise _refuse(
                    verb,
                    "native_end_lifecycle_busy",
                    f"Request deadline expired before dry-run host preflight for {session_id}",
                )
            preflight = await _invoke_worktrees_end_session(
                project=project,
                worktree_id=worktree_id,
                session_id=session_id,
                dry_run=True,
                force=force,
                timeout=rem,
                expected_pid=helper_expected_pid,
                expected_started_at=helper_expected_started,
                absent_only=helper_absent_only,
            )
            if preflight.get("ok") is not True:
                raw_code = str(preflight.get("code") or "native_end_unconfirmed")
                err_msg = str(preflight.get("error") or raw_code)
                raise _refuse(
                    verb, raw_code, err_msg, status=502 if raw_code == "native_end_unconfirmed" else 409,
                )
            if bool(preflight.get("already_gone", False)):
                raise _refuse(
                    verb,
                    "native_end_owner_unsupported" if standalone_hosts else "native_end_owner_unavailable",
                    (
                        f"Session {session_id} is held by a live standalone Session Host outside a local mux session"
                        if standalone_hosts
                        else "Standalone Session Host inventory is incomplete; cannot confirm absence"
                    ),
                )

        # Complete async custody and transcript rechecks FIRST, then synchronously reread
        # the exact live row and represented obligations with ZERO intervening awaits right
        # before invoking the mutating helper.
        if not dry_run:
            re_custody_code, re_custody_msg, self_reservation_id = await _checked_custody_bounded(
                time.time(),
            )
            if re_custody_code is not None:
                raise _refuse(verb, re_custody_code, re_custody_msg or re_custody_code)
            await _check_transcript_busy_async(session_id, verb=verb, deadline=deadline)
            fresh_row = get_live_session_exact(db, session_id)
            if fresh_row is None or str(fresh_row.get("status") or "") in {"expired", "taken-over"}:
                raise _refuse(
                    verb,
                    "native_end_unavailable",
                    f"Exact live session {session_id} is no longer registered",
                    status=404,
                )
            if fresh_row.get("worktree_id") != worktree_id:
                raise _refuse(
                    verb,
                    "expected_native_mismatch",
                    f"Registered session {session_id} changed worktree before {verb}",
                )
            _check_represented_busy_and_idle_sync(
                request, db, fresh_row, session_id, if_idle=if_idle, verb=verb,
                now=time.time(), known_aliases=known_aliases,
            )

        rem = deadline - asyncio.get_running_loop().time()
        if rem <= 0:
            raise _refuse(
                verb,
                "native_end_lifecycle_busy",
                f"Request deadline expired before invoking agent-worktrees for {session_id}",
            )
        wt_result = await _invoke_worktrees_end_session(
            project=project,
            worktree_id=worktree_id,
            session_id=session_id,
            dry_run=dry_run,
            force=force,
            timeout=rem,
            manager=manager,
            expected_pid=helper_expected_pid,
            expected_started_at=helper_expected_started,
            absent_only=helper_absent_only,
            known_aliases=known_aliases,
        )
        if wt_result.get("ok") is not True:
            raw_code = str(wt_result.get("code") or "native_end_unconfirmed")
            err_msg = str(wt_result.get("error") or raw_code)
            http_status = 502 if raw_code == "native_end_unconfirmed" else 409
            raise _refuse(verb, raw_code, err_msg, status=http_status)

        already_gone = bool(wt_result.get("already_gone", False))
        if already_gone and (standalone_hosts or not host_obs_complete):
            raise _refuse(
                verb,
                "native_end_owner_unsupported" if standalone_hosts else "native_end_owner_unavailable",
                (
                    f"Session {session_id} is held by a live standalone Session Host outside a local mux session"
                    if standalone_hosts
                    else "Standalone Session Host inventory is incomplete; cannot confirm absence"
                ),
            )

        method = str(wt_result.get("method") or ("already_gone" if already_gone else ("hard" if force else "graceful")))
        if dry_run:
            if verb == "end":
                return LiveExactEndResult(
                    session_id=session_id,
                    native_session_id=session_id,
                    worktree_id=worktree_id,
                    status="dry_run",
                    assignment_released=False,
                    history_preserved=True,
                    dry_run=True,
                    would_end=bool(wt_result.get("would_end", not already_gone)),
                    already_gone=already_gone,
                    method=method,
                ).model_dump()
            return LiveExactStopResult(
                session_id=session_id,
                native_session_id=session_id,
                worktree_id=worktree_id,
                status="dry_run",
                host_reclaimed=False,
                history_preserved=True,
                dry_run=True,
                would_stop=bool(wt_result.get("would_end", not already_gone)),
                already_gone=already_gone,
                method=method,
            ).model_dump()

        # If a headed standalone Session Host was associated with this mux pane,
        # confirm it exited alongside the mux pane before committing retirement.
        if standalone_hosts:
            poll_end = min(deadline, asyncio.get_running_loop().time() + 1.5)
            while await asyncio.to_thread(_hosts_still_alive, standalone_hosts):
                if asyncio.get_running_loop().time() >= poll_end:
                    raise _refuse(
                        verb,
                        "native_end_unconfirmed",
                        f"Associated standalone Session Host for {session_id} is still running after mux exit",
                        status=502,
                    )
                await asyncio.sleep(0.1)

        try:
            commit = retire_live_session_exact(
                db,
                session_id,
                worktree_id=worktree_id,
                pid=row_pid,
                process_started_at=row_started,
                release_assignment=(verb == "end"),
                now=time.time(),
                release_reservation_id=self_reservation_id if verb == "end" else None,
                known_aliases=known_aliases,
            )
        except ValueError as exc:
            raise _refuse(verb, str(exc), f"Live registration changed during {verb}") from exc
        except Exception as exc:
            raise _refuse(
                verb,
                "native_end_unconfirmed",
                f"Failed to commit live session retirement: {exc}",
                status=502,
            ) from exc

        clear_live_subagents(session_id)
        _emit_ended_and_drop(
            request,
            session_id=session_id,
            worktree_id=worktree_id,
            reason=f"bridge_exact_{verb}",
            exit_code=0,
            source=f"bridge_exact_{verb}",
            registered_at=commit.get("registered_at"),
        )

        if verb == "end":
            return LiveExactEndResult(
                session_id=session_id,
                native_session_id=session_id,
                worktree_id=worktree_id,
                status="ended",
                assignment_released=True,
                history_preserved=True,
                dry_run=False,
                already_gone=already_gone,
                method=method,
            ).model_dump()
        return LiveExactStopResult(
            session_id=session_id,
            native_session_id=session_id,
            worktree_id=worktree_id,
            status="stopped",
            host_reclaimed=False,
            history_preserved=True,
            dry_run=False,
            already_gone=already_gone,
            method=method,
        ).model_dump()


@router.post("/api/v1/live-sessions/{session_id}/end/exact", response_model=LiveExactEndResult)
async def end_live_session_exact(
    session_id: str, request: Request, body: LiveExactEndBody,
) -> dict[str, Any]:
    return await _retire_live_exact(
        request,
        session_id,
        worktree_id=body.worktree_id,
        if_idle=body.if_idle,
        force=body.force,
        dry_run=body.dry_run,
        verb="end",
    )


@router.post("/api/v1/live-sessions/{session_id}/stop/exact", response_model=LiveExactStopResult)
async def stop_live_session_exact(
    session_id: str, request: Request, body: LiveExactStopBody,
) -> dict[str, Any]:
    return await _retire_live_exact(
        request,
        session_id,
        worktree_id=body.worktree_id,
        if_idle=False,
        force=body.force,
        dry_run=body.dry_run,
        verb="stop",
    )
