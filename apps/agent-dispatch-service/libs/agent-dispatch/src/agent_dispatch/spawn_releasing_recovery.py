"""Recover aged handleless releases without losing receipt-backed native custody."""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from .client import DispatchError
from .ordinary_native_bindings import RESERVATION_NATIVE_IDENTITY_PROTOCOL
from .queue_records import SpawnState, Status, TaskError

log = logging.getLogger("agent-dispatch.supervisor")

#: How long a handle-less RELEASING reservation may sit before this sweep
#: treats it as stranded. Mirrors :data:`agent_dispatch.supervisor
#: ._MIN_RESERVING_TIMEOUT_SECONDS` -- the same conservative bound already
#: trusted for the sibling "stuck mid-launch" gap (#3354), not a new
#: judgment call.
STRANDED_RELEASING_TIMEOUT_SECONDS = 600.0


def _reservation_recorded_on_other_host(
    supervisor: Any, reservation: dict[str, Any],
) -> bool:
    """Return True when recorded creating/execution hosts disagree with supervisor.machine."""
    recorded = [
        host.strip().casefold()
        for field in ("creating_host", "execution_machine")
        if isinstance((host := reservation.get(field)), str) and host.strip()
    ]
    if not recorded:
        return False
    machine = getattr(supervisor, "machine", None)
    if not isinstance(machine, str) or not machine.strip():
        return True
    normalized = machine.strip().casefold()
    return any(host != normalized for host in recorded)


def _pool_releasing_worktree_confirmed_absent(
    supervisor: Any, reservation: dict[str, Any], task: dict[str, Any],
) -> bool:
    """Confirm positive local absence for a handle-less pool RELEASING row.

    Mirrors ``Supervisor._reserving_worktree_confirmed_absent``: age alone can
    never retire an accountable pool placement, so this requires every
    identity, ownership, creating-host, and unresolved-retry guard to hold
    before probing ``worktree_directory_present_fn`` and requiring an explicit
    ``False`` return.
    """
    worktree = reservation.get("worktree")
    probe_project = reservation.get("allocation_project")
    creating_host = reservation.get("creating_host")
    execution_machine = reservation.get("execution_machine")
    machine = getattr(supervisor, "machine", None)
    if (
        reservation.get("session_handle")
        or reservation.get("cooling_token")
        or task.get("owner") is not None
        or task.get("owner_session_id") is not None
        or not isinstance(worktree, str)
        or not worktree
        or reservation.get("worktree_ownership") != "created"
        or not isinstance(creating_host, str)
        or not isinstance(machine, str)
        or not machine
        or creating_host.casefold() != machine.casefold()
        or (
            isinstance(execution_machine, str)
            and execution_machine.strip()
            and execution_machine.strip().casefold() != machine.casefold()
        )
        or not isinstance(probe_project, str)
        or not probe_project
    ):
        return False
    if (
        reservation.get("startup_complete") is not True
        and reservation.get("startup_fenced") is not True
    ):
        from .supervisor_pool_retry import reconcile_retry_completion

        if reconcile_retry_completion(supervisor, reservation, task, observe_only=True) is not None:
            return False
    probe = getattr(supervisor, "worktree_directory_present_fn", None)
    if probe is None:
        return False
    try:
        return probe(worktree, probe_project) is False
    except Exception:
        return False


def qualified_handleless_identity(
    supervisor: Any, reservation: dict[str, Any],
) -> dict[str, Any] | None:
    """Refresh exact identity; legacy missing fields are not proof of absence."""
    key = reservation["key"]
    try:
        current = supervisor.client.get_reservation(key)
    except DispatchError as exc:
        log.warning("release %s identity remains unavailable: %s", key, exc)
        return None
    if not isinstance(current, dict):
        return None
    if (
        current.get("reservation_native_identity_protocol") != RESERVATION_NATIVE_IDENTITY_PROTOCOL
        or "reservation_native_session_id" not in current
        or "reservation_native_identity_error" not in current
        or current["reservation_native_identity_error"]
    ):
        log.warning("release %s lacks qualified native identity evidence", key)
        return None
    native = current["reservation_native_session_id"]
    if native is not None and (not isinstance(native, str) or not native):
        log.warning("release %s has invalid native identity evidence", key)
        return None
    return current


def retire_historical_native(
    supervisor: Any, reservation: dict[str, Any], task: dict[str, Any], *,
    native_session_id: str | None = None,
) -> int:
    """Observe the original native, never conclude its successor's workspace."""
    if (
        reservation.get("startup_complete") is not True
        and reservation.get("startup_fenced") is not True
        or reservation.get("cooling_token")
    ):
        supervisor._retain_terminal_startup(reservation, task, "historical startup or cooling unresolved")
        return 0
    from . import tracking
    from .spawn_factories import _parse_fleet_body_handle, _parse_local_body_handle
    handle = reservation.get("session_handle")
    if not handle and reservation.get("driver") == "cli":
        handle = native_session_id
    if not isinstance(handle, str) or not handle:
        return 0
    fleet = _parse_fleet_body_handle(handle)
    local = _parse_local_body_handle(handle)
    try:
        if fleet is not None:
            verdict = supervisor.fleet_verdict_fn(*fleet)
        elif local is not None:
            verdict = supervisor.local_body_verdict_fn(local)
        else:
            machine = supervisor._retained_cli_machine(reservation, task)
            worktree = reservation.get("worktree")
            if not machine or not worktree:
                return 0
            verdict = supervisor.verdict_fn(worktree, machine, handle)
        if verdict != tracking.GONE:
            return 0
        supervisor.client.retire_spawn(reservation["key"], exact_absence=True)
    except (DispatchError, OSError) as exc:
        log.warning("historical native retirement %s remains pending: %s", reservation["key"], exc)
        return 0
    return 1


def recover_stranded_releasing_reservations(
    supervisor: Any, *, now: float | None = None
) -> int:
    """Reconcile identity before applying the bounded empty-launch recovery.

    A missing handle can still have a durable acquisition receipt. Such a native
    uses the existing startup fence and exact-absence retirement path; LIVE,
    UNKNOWN and unavailable identity evidence retain custody. Only a genuinely
    empty unassigned legacy attempt may use age-based force-fail, whose write
    transaction checks native and pool custody again against concurrent changes.
    """
    now = time.time() if now is None else now
    recovered = 0
    candidates: dict[str, dict[str, Any]] = {}
    for res in supervisor._pool_reservations(state=SpawnState.RELEASING):
        key = str(res.get("key") or "")
        if key:
            candidates[key] = res
    if getattr(supervisor, "labels", None) or getattr(supervisor, "_configured_pool_mode", False):
        concluded_statuses = ",".join(sorted(Status.CONCLUDED))
        page_limit = 200
        cursor = getattr(supervisor, "_concluded_releasing_cursor", None)
        query_kwargs: dict[str, Any] = {
            "state": SpawnState.RELEASING,
            "repo": getattr(supervisor, "repo", None),
            "task_status": concluded_statuses,
            "limit": page_limit,
        }
        if isinstance(cursor, tuple) and len(cursor) == 2:
            query_kwargs["before_reserved_at"] = cursor[0]
            query_kwargs["before_key"] = cursor[1]
        try:
            concluded_rows = supervisor.client.list_reservations(**query_kwargs)
        except (DispatchError, httpx.TransportError, TypeError) as exc:
            log.warning("concluded releasing reservation scan failed: %s", exc)
            concluded_rows = []
            next_cursor = cursor
        else:
            if len(concluded_rows) >= page_limit:
                last = concluded_rows[-1]
                last_ts = last.get("reserved_at")
                last_key = last.get("key")
                next_cursor = (
                    (float(last_ts), str(last_key))
                    if isinstance(last_ts, (int, float)) and isinstance(last_key, str) and last_key
                    else None
                )
            else:
                next_cursor = None
        setattr(supervisor, "_concluded_releasing_cursor", next_cursor)
        for res in concluded_rows:
            key = str(res.get("key") or "")
            if key and key not in candidates:
                candidates[key] = res
    for key, res in candidates.items():
        if res.get("session_handle"):
            continue  # a real handle exists -- the liveness-checked path owns this
        reserved_at = res.get("reserved_at")
        updated_at = res.get("updated_at")
        anchor = updated_at if isinstance(updated_at, (int, float)) else reserved_at
        if not isinstance(anchor, (int, float)):
            continue  # no timestamp to bound against -- never guess
        if (now - anchor) < STRANDED_RELEASING_TIMEOUT_SECONDS:
            continue  # still within the ordinary release window
        try:
            task = supervisor.client.get(res["task_id"])
        except DispatchError:
            continue  # task vanished; leave the reservation for a human
        matches_pool = supervisor._matches_pool(task)
        task_concluded = task.get("status") in Status.CONCLUDED
        if not matches_pool and not task_concluded:
            continue
        current = qualified_handleless_identity(supervisor, res)
        if current is None:
            continue
        if current.get("state") != SpawnState.RELEASING or current.get("session_handle"):
            continue
        native = current["reservation_native_session_id"]
        if native is not None:
            if not matches_pool:
                continue
            recovered += retire_historical_native(
                supervisor, current, task, native_session_id=native,
            )
            continue
        pool_bound = current.get("reservation_pool_bound")
        if pool_bound is not False:
            if not matches_pool or pool_bound is not True or not _pool_releasing_worktree_confirmed_absent(
                supervisor, current, task,
            ):
                log.warning("release %s retains pool or unqualified placement custody", key)
                continue
            try:
                detail = (
                    "auto-recovered by recover_stranded_releasing_reservations: "
                    f"pool RELEASING with no session_handle for "
                    f"{now - anchor:.0f}s (>= "
                    f"{STRANDED_RELEASING_TIMEOUT_SECONDS:.0f}s bound) and "
                    f"created worktree {current.get('worktree')!r} positively "
                    "confirmed absent on creating host"
                )
                supervisor.client.retire_spawn(
                    key,
                    exact_absence=True,
                    detail=detail,
                    conclusion_state="skipped",
                    expected_worktree=current.get("worktree"),
                    expected_startup_revision=current.get("startup_revision"),
                    require_no_native=True,
                )
            except (DispatchError, TaskError, httpx.TransportError):
                log.exception(
                    "failed to auto-recover confirmed-absent pool releasing reservation %s",
                    key,
                )
                continue
            recovered += 1
            log.warning(
                "auto-recovered confirmed-absent pool releasing reservation %s for task %s "
                "(handle-less, worktree %r absent, stuck %.0fs)",
                key,
                task.get("id"),
                current.get("worktree"),
                now - anchor,
            )
            continue
        if _reservation_recorded_on_other_host(supervisor, current):
            log.warning(
                "release %s belongs to another host; skipping unbound recovery", key
            )
            continue
        try:
            supervisor.client.fail_spawn(
                key,
                force=True,
                detail=(
                    "auto-recovered by recover_stranded_releasing_reservations: "
                    f"RELEASING with no session_handle for "
                    f"{now - anchor:.0f}s (>= "
                    f"{STRANDED_RELEASING_TIMEOUT_SECONDS:.0f}s bound) -- "
                    "nothing an exact-absence proof could ever confirm, so "
                    "this would otherwise block its exclusive_key forever "
                    "(copilot-extensions#3179)"
                ),
            )
        except (DispatchError, httpx.TransportError):
            log.exception(
                "failed to auto-recover stranded releasing reservation %s", key
            )
            continue
        recovered += 1
        log.warning(
            "auto-recovered stranded releasing reservation %s for task %s "
            "(handle-less, stuck %.0fs -- copilot-extensions#3179)",
            key,
            task.get("id"),
            now - anchor,
        )
    return recovered
