"""agent-dispatch doctor (Boundary I / ThomasMichon/copilot-extensions#2577):
distinguish a genuinely *orphaned* held/suspended task from ordinary in-flight
work or merely ambiguous liveness, and offer one narrowly-scoped, explicit
repair.

Background: ``agent-dispatch health``'s ``liveness_gc`` loop already
classifies every held task's liveness, but a hibernating task (suspended,
its session deliberately torn down while a detached waiter blocks on some
external event -- see :mod:`agent_dispatch.hibernation`) is *correctly*
ambiguous there: an absent live session is the intended, healthy state of
that pattern, not evidence of death. The only signal strong enough to know a
hibernating task can *never* self-resolve is that its expected worktree is
now provably gone -- reclaimed by agent-worktrees, e.g. by the exact
finalize-vs-suspended-task race #2584 fixes going forward, or by any other
means (a manual ``rm``, an operator ``cleanup``). This module checks for
*that* specific, confirmed condition and, only there, offers to unbind the
task and return it to ``queued`` so a fresh attempt can proceed.

Every other case -- a merely stale lease, an indeterminate agent-worktrees
lookup, a task with no reservation to check -- is surfaced for visibility
but never auto-repaired. This mirrors the design constraint from #2577's
discussion: never re-create/re-queue on a guess, only on confirmed
deletion, and never race a second attempt against one still legitimately
in flight.

**Reservation-history liveness (ThomasMichon/copilot-extensions#2884):** the
coordinator only ever attaches a task's *latest* spawn reservation (see
``coordinator.py``'s ``result["spawn_reservation"] = asdict(latest)``), so
the checks above -- like an operator reading ``owner``/``owner_session_id``
by hand -- only ever see the most recent attempt. A *later* attempt can die
while an *earlier* attempt's session is still alive and fully resumable, and
nothing re-checks that earlier attempt once a newer reservation shadows it.
``diagnose`` optionally accepts that task's full reservation history
(``DispatchClient.list_reservations(task_id=...)``) and, when given, checks
every attempt's actual embody-session liveness **by session id** (not the
task's ``owner`` worker_id/lane label, which reflects only the latest
attempt) before falling through to the worktree/lease checks above. Finding
a live earlier attempt is the single highest-priority verdict this module
reports, since it is both the most actionable ("resume that session") and
the one existing tooling was structurally blind to.
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .client import DispatchError
from .ordinary_native_bindings import RESERVATION_NATIVE_IDENTITY_PROTOCOL
from .procutil import agent_worktrees_launch_prefix, no_window_kwargs
from .queue_records import SpawnState, Status
from .spawn_factories import _parse_fleet_body_handle, _parse_local_body_handle
from .spawn_releasing_recovery import STRANDED_RELEASING_TIMEOUT_SECONDS

log = logging.getLogger("agent-dispatch.doctor")

if TYPE_CHECKING:
    from .client import DispatchClient

#: Tri-state embody-session liveness verdicts (mirror ``tracking.LIVE/GONE/
#: UNKNOWN``); duplicated here so this module takes no import dependency on
#: the resolver, matching the rest of the engine's degrade-safe convention.
SESSION_LIVE = "live"
SESSION_GONE = "gone"
SESSION_UNKNOWN = "unknown"

#: The verdict reported when an earlier spawn attempt's session is confirmed
#: live but shadowed by a later, dead/unknown attempt (see #2884).
EARLIER_ATTEMPT_LIVE_VERDICT = "earlier_attempt_live"

#: The verdict reported when a task's reservation-history fetch itself may be
#: incomplete (returned exactly :data:`_RESERVATION_HISTORY_LIMIT` rows --
#: the list API has no cursor, so this is the signal that more history could
#: exist beyond the page). Reported instead of guessing from a partial page,
#: since a truncated read could hide the very live earlier attempt this
#: check exists to find.
RESERVATION_HISTORY_TRUNCATED_VERDICT = "reservation_history_truncated"

#: Requested page size for a task's full spawn-reservation history. The
#: ``list_reservations`` API has no cursor/offset, only ``limit`` -- so this
#: is not true pagination, just a page large enough that no real task (bounded
#: by the engine's own max-attempts dead-lettering, ordinarily single digits)
#: could plausibly exceed it. If a task somehow *does* return exactly this
#: many rows, :data:`RESERVATION_HISTORY_TRUNCATED_VERDICT` is reported rather
#: than silently analyzing a possibly-incomplete page.
_RESERVATION_HISTORY_LIMIT = 100_000

#: agent-worktrees tracking statuses that mean "this worktree is no longer a
#: live, resumable checkout" -- confirmed-gone for doctor purposes. A record
#: that agent-worktrees no longer tracks *at all* (pruned so thoroughly even
#: the tracking file is gone) is folded into the same bucket by
#: :func:`resolve_worktree` reporting ``{"status": "absent"}``.
GONE_STATUSES = frozenset({"finalized", "orphaned", "absent"})

#: How long a ``started`` task's lease may sit expired, with no reported
#: activity, before doctor calls it out as ``stale_lease``. Purely advisory
#: (never auto-repaired): only a confirmed-gone worktree justifies an
#: automatic repair.
DEFAULT_STALE_LEASE_GRACE_SECONDS = 3600.0

#: Task statuses doctor examines via the bounded repo/label sweep. ``queued``/
#: ``proposed`` are deliberately excluded here -- a repo's queued backlog can
#: be arbitrarily large and would consume this query's own ``limit`` before
#: claimed/started/suspended rows are ever seen. A queued task stuck behind a
#: failed spawn reservation is instead found via a **separate**, reservation-
#: state-filtered query -- see :func:`find_stuck_queued_reservations`, which
#: never competes with this sweep's own limit.
EXAMINED_STATUSES = ("claimed", "started", "suspended")

#: The one verdict :func:`repair` will act on automatically.
REPAIRABLE_VERDICT = "orphaned_worktree_gone"

#: Verdict for a ``queued`` task whose latest spawn reservation is in the
#: terminal :data:`SpawnState.FAILED` state -- i.e. a prior attempt
#: genuinely failed (not merely in flight: ``reserving``/``spawned``/
#: ``cold``/``releasing`` are all legitimate active states for a task still
#: showing as ``queued`` and must never be reported here) -- and the task
#: landed back in ``queued`` with nothing surfacing *why*
#: (#5209). Purely advisory: a queued task may legitimately pick up and
#: retry on the scheduler's own next pass, so this is never auto-repaired --
#: see :func:`repair`'s verdict check.
QUEUED_STUCK_RESERVATION_VERDICT = "queued_with_reservation_detail"

#: Verdict for an aged handle-less ``RELEASING`` reservation whose worktree
#: absence could not be positively confirmed via :func:`resolve_worktree`
#: (for example, CLI lookup returned ``None`` or no worktree was recorded),
#: preventing ``diagnose`` from falsely reporting ``healthy``.
STRANDED_RELEASING_VERDICT = "stranded_releasing_reservation"


@dataclass(frozen=True)
class Diagnosis:
    """One task's doctor verdict."""

    task_id: str
    status: str
    # "healthy" | "orphaned_worktree_gone" | "stale_lease" | "unknown" |
    # "earlier_attempt_live" | "queued_with_reservation_detail"
    verdict: str
    detail: str
    worktree_id: str | None = None
    reservation_key: str | None = None
    owner: str | None = None
    #: Set only for :data:`EARLIER_ATTEMPT_LIVE_VERDICT`: the earlier attempt
    #: number, its confirmed-live embody session id, and (for a fleet body
    #: only) the pool host it's live on -- the facts an operator needs to
    #: actually recover it (``agent-bridge resume <live_session_id>``, run on
    #: ``live_host`` when set, then reattach a fresh task).
    live_attempt: int | None = None
    live_session_id: str | None = None
    live_host: str | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "task_id": self.task_id,
            "status": self.status,
            "verdict": self.verdict,
            "detail": self.detail,
            "worktree_id": self.worktree_id,
            "reservation_key": self.reservation_key,
            "owner": self.owner,
        }
        # Only present when this diagnosis actually carries live-attempt data
        # (verdict == EARLIER_ATTEMPT_LIVE_VERDICT) -- every other verdict's
        # JSON shape is unchanged from before reservation-history liveness
        # existed, preserving exact-consumer compatibility.
        if self.live_attempt is not None:
            out["live_attempt"] = self.live_attempt
            out["live_session_id"] = self.live_session_id
            out["live_host"] = self.live_host
        return out


def _default_local_session_verdict(session_id: str) -> str:
    from . import embody

    return embody.local_body_verdict(session_id)


def _default_fleet_session_verdict(host: str, session_id: str) -> str:
    from . import embody

    return embody.fleet_body_verdict(host, session_id)


def session_handle_verdict(
    session_handle: str | None,
    *,
    local_verdict: Callable[[str], str] = _default_local_session_verdict,
    fleet_verdict: Callable[[str, str], str] = _default_fleet_session_verdict,
) -> tuple[str, str | None, str | None]:
    """Decode one reservation ``session_handle`` and probe its liveness.

    Returns ``(verdict, session_id, host)``: ``host`` is set only for a
    decoded ``fleet-body:`` handle. An undecodable handle (a worktree-backed
    embody, or none at all) reports :data:`SESSION_UNKNOWN` with no session
    id/host -- never treated as death. Shared by the reservation-history walk
    below and any other caller (e.g. the CLI's abandon-liveness guard)
    that needs one handle's plain current-attempt liveness verdict.
    """
    fleet = _parse_fleet_body_handle(session_handle)
    if fleet is not None:
        host, sid = fleet
        return fleet_verdict(host, sid), sid, host
    local_sid = _parse_local_body_handle(session_handle)
    if local_sid is not None:
        return local_verdict(local_sid), local_sid, None
    return SESSION_UNKNOWN, None, None


def _reservation_session_liveness(
    reservations: list[dict[str, Any]],
    *,
    local_verdict: Callable[[str], str],
    fleet_verdict: Callable[[str, str], str],
) -> Diagnosis | None:
    """Walk a task's full spawn-reservation history, newest attempt last, and
    report an :data:`EARLIER_ATTEMPT_LIVE_VERDICT` diagnosis iff the *latest*
    attempt's session is not confirmed live but an *earlier* attempt's is.

    Returns ``None`` when there is nothing actionable here (no reservations,
    the latest attempt is itself live, or no attempt has a live session) --
    the caller falls through to the ordinary worktree/lease checks in that
    case. Never raises: a liveness probe failure is :data:`SESSION_UNKNOWN`,
    never treated as death, mirroring the supervisor's own liveness GC.
    """
    if not reservations:
        return None
    ordered = sorted(reservations, key=lambda r: r.get("attempt") or 0)
    latest = ordered[-1]

    def _session_verdict(
        res: dict[str, Any],
    ) -> tuple[str, int | None, str | None, str | None]:
        verdict, sid, host = session_handle_verdict(
            res.get("session_handle"), local_verdict=local_verdict, fleet_verdict=fleet_verdict
        )
        return verdict, res.get("attempt"), sid, host

    latest_verdict, _, _, _ = _session_verdict(latest)
    if latest_verdict == SESSION_LIVE:
        return None  # the current attempt is itself alive -- nothing shadowed.

    for res in reversed(ordered[:-1]):
        verdict, attempt, session_id, host = _session_verdict(res)
        if verdict == SESSION_LIVE and session_id is not None:
            where = f" on host {host!r}" if host else ""
            return Diagnosis(
                task_id=str(latest.get("task_id") or ""),
                status="",  # filled in by the caller, which has the task row
                verdict=EARLIER_ATTEMPT_LIVE_VERDICT,
                detail=(
                    f"attempt {attempt} session {session_id!r} is live and "
                    f"resumable{where}, but attempt {latest.get('attempt')} "
                    "(the task's current tracked reservation) is "
                    f"{'unknown' if latest_verdict == SESSION_UNKNOWN else 'gone'} "
                    f"-- resume the earlier session (`agent-bridge resume "
                    f"{session_id}`{f' on {host}' if host else ''}), then "
                    "reattach a fresh task to it"
                ),
                reservation_key=latest.get("key"),
                live_attempt=attempt,
                live_session_id=session_id,
                live_host=host,
            )
    return None


def _default_local_machine() -> str | None:
    from .remote_dispatch import local_machine

    return local_machine()


def _reservation_is_remote(
    reservation: dict[str, Any], local_host: str | None,
) -> bool:
    """Return True when recorded creating/execution hosts disagree with ``local_host``."""
    recorded = [
        host.strip().casefold()
        for field in ("execution_machine", "creating_host")
        if isinstance((host := reservation.get(field)), str) and host.strip()
    ]
    if not recorded:
        return False
    if not isinstance(local_host, str) or not local_host.strip():
        return True
    normalized_local = local_host.strip().casefold()
    return any(host != normalized_local for host in recorded)


def resolve_worktree(
    worktree_id: str, *, project: str | None = None, timeout: float = 15.0,
) -> dict[str, Any] | None:
    """Best-effort resolve one worktree's agent-worktrees tracking record.

    Returns ``None`` when the CLI is unavailable or the call fails outright
    -- an *indeterminate* result :func:`diagnose` must never treat as gone.
    An empty/absent record (agent-worktrees no longer tracks this worktree at
    all) reports back as ``{"status": "absent"}``, itself a confirmed-gone
    signal (see :data:`GONE_STATUSES`). Passing ``project`` scopes the lookup
    so ``agent-dispatch doctor`` works accurately outside a repository CWD,
    and ``--include-other-platforms`` prevents a live worktree on another
    local platform from being misclassified as absent.
    """
    prefix = agent_worktrees_launch_prefix()
    if prefix is None:
        return None
    argv = [*prefix]
    if isinstance(project, str) and project:
        argv.extend(["--project", project])
    argv.extend([
        "list", "--json", "--all", "--include-other-platforms",
        "--worktree-id", worktree_id,
    ])
    try:
        result = subprocess.run(  # noqa: S603 -- fixed argv, launcher resolved locally
            argv,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            **no_window_kwargs(),
        )
        payload = json.loads(result.stdout or "{}")
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        return None
    if result.returncode != 0 or not isinstance(payload, dict):
        return None
    availability = payload.get("availability")
    if isinstance(availability, dict):
        avail_status = availability.get("status")
        if isinstance(avail_status, str) and avail_status.strip().casefold() in {
            "advisory",
            "stale",
        }:
            return None
    worktrees = payload.get("worktrees")
    if not isinstance(worktrees, list):
        return None
    if not worktrees:
        return {"status": "absent"}
    first = worktrees[0]
    return first if isinstance(first, dict) else None


def diagnose(
    task: dict[str, Any],
    *,
    now: float | None = None,
    stale_lease_grace_seconds: float = DEFAULT_STALE_LEASE_GRACE_SECONDS,
    resolve: Callable[[str], dict[str, Any] | None] = resolve_worktree,
    reservations: list[dict[str, Any]] | None = None,
    local_session_verdict: Callable[[str], str] = _default_local_session_verdict,
    fleet_session_verdict: Callable[[str, str], str] = _default_fleet_session_verdict,
    local_machine: str | None = None,
) -> Diagnosis:
    """Diagnose one held/suspended task dict (as returned by ``list``/``show``).

    ``reservations`` is optional and, when given (that task's full
    ``DispatchClient.list_reservations(task_id=...)`` history, any order),
    checked **first**: if an earlier attempt's embody session is confirmed
    live while the task's current (latest) reservation is not, this reports
    :data:`EARLIER_ATTEMPT_LIVE_VERDICT` immediately -- the reservation-
    history gap this module exists to close (see #2884). Omitting
    ``reservations`` (the default) leaves every other check and the return
    shape byte-for-byte unchanged, so existing callers/tests are unaffected.
    """
    now = time.time() if now is None else now
    task_id = task.get("id", "")
    status = task.get("status", "")
    owner = task.get("owner")
    reservation = task.get("spawn_reservation") or {}
    worktree_id = reservation.get("worktree")
    reservation_key = reservation.get("key")

    def result(verdict: str, detail: str) -> Diagnosis:
        return Diagnosis(
            task_id=task_id,
            status=status,
            verdict=verdict,
            detail=detail,
            worktree_id=worktree_id,
            reservation_key=reservation_key,
            owner=owner,
        )

    if reservations:
        history_diagnosis = _reservation_session_liveness(
            reservations,
            local_verdict=local_session_verdict,
            fleet_verdict=fleet_session_verdict,
        )
        if history_diagnosis is not None:
            # `_reservation_session_liveness` doesn't know this task's status
            # (it only sees reservations) -- stamp it in from the task row.
            return Diagnosis(
                task_id=task_id or history_diagnosis.task_id,
                status=status,
                verdict=history_diagnosis.verdict,
                detail=history_diagnosis.detail,
                worktree_id=worktree_id,
                reservation_key=history_diagnosis.reservation_key or reservation_key,
                owner=owner,
                live_attempt=history_diagnosis.live_attempt,
                live_session_id=history_diagnosis.live_session_id,
                live_host=history_diagnosis.live_host,
            )

    if status == "queued" and reservation.get("state") == SpawnState.FAILED:
        attempt = reservation.get("attempt")
        # `detail` carries the spawn failure itself; `conclusion_detail` is
        # cleanup/conclusion metadata recorded alongside it. Report the root
        # failure first and append conclusion metadata only when present, so
        # cleanup bookkeeping never hides the actual error.
        root_detail = reservation.get("detail") or "no further detail recorded"
        failure_detail = root_detail
        conclusion_detail = reservation.get("conclusion_detail")
        if conclusion_detail and conclusion_detail != root_detail:
            failure_detail = f"{root_detail} (conclusion: {conclusion_detail})"
        return result(
            QUEUED_STUCK_RESERVATION_VERDICT,
            f"queued task's latest spawn reservation (attempt {attempt}) is "
            f"FAILED -- it tried to spawn before landing back in queued and "
            f"nothing else surfaces why: {failure_detail}",
        )

    if worktree_id:
        resolved_host = (
            local_machine if local_machine is not None else _default_local_machine()
        )
        if not _reservation_is_remote(reservation, resolved_host):
            project = reservation.get("allocation_project")
            if resolve is resolve_worktree and isinstance(project, str) and project:
                wt = resolve_worktree(worktree_id, project=project)
            else:
                wt = resolve(worktree_id)
            if wt is not None:
                wt_status = wt.get("status")
                if wt_status in GONE_STATUSES:
                    return result(
                        REPAIRABLE_VERDICT,
                        f"worktree {worktree_id!r} is {wt_status} -- this task can never "
                        "resume there; safe to unbind and re-queue",
                    )

    if reservation.get("state") == SpawnState.RELEASING and not reservation.get("session_handle"):
        updated_at = reservation.get("updated_at")
        reserved_at = reservation.get("reserved_at")
        anchor = updated_at if isinstance(updated_at, (int, float)) else reserved_at
        if isinstance(anchor, (int, float)) and (now - anchor) >= STRANDED_RELEASING_TIMEOUT_SECONDS:
            age = now - anchor
            detail = reservation.get("detail") or "no detail recorded"
            return result(
                STRANDED_RELEASING_VERDICT,
                f"spawn reservation {reservation_key} has remained handle-less in "
                f"RELEASING for {age:.0f}s ({detail}) -- verify worktree/session "
                "absence and clear with `agent-dispatch reservations fail "
                f"{reservation_key} --force"
                f"{' --confirmed-absent' if worktree_id else ''}`",
            )

    if status == "started":
        lease_expires_at = task.get("lease_expires_at")
        activity = task.get("activity")
        if lease_expires_at and not activity:
            stale_for = now - lease_expires_at
            if stale_for > stale_lease_grace_seconds:
                return result(
                    "stale_lease",
                    f"lease expired {stale_for:.0f}s ago with no reported activity -- "
                    "the process may be normally parked; verify the persistent session "
                    "and its wake path before diagnosing a failed assignment. "
                    "The worktree was not confirmed gone; not auto-repaired.",
                )

    if worktree_id is None:
        return result("unknown", "no spawn reservation/worktree on record to check")

    return result("healthy", "no orphan signal found")


def _default_worktree_directory_present(
    worktree: str, *, project: str | None = None,
) -> bool | None:
    from .tracking import worktree_directory_present

    return worktree_directory_present(worktree, project=project)


def _retire_queued_releasing_reservation(
    diagnosis: Diagnosis, client: DispatchClient, *, reason: str,
) -> dict[str, Any] | None:
    """Atomically close startup and retire a qualified handle-less RELEASING row.

    Returns ``None`` when the caller is a minimal test stub without
    ``get_reservation``/``retire_spawn`` or when the reservation is not in
    ``RELEASING``, letting ``repair()`` fall back to ``fail_spawn``.
    """
    get_res = getattr(client, "get_reservation", None)
    retire = getattr(client, "retire_spawn", None)
    if not callable(get_res) or not callable(retire) or not diagnosis.reservation_key:
        return None
    current = get_res(diagnosis.reservation_key)
    if not isinstance(current, dict) or current.get("state") != SpawnState.RELEASING:
        state = current.get("state") if isinstance(current, dict) else None
        return {
            "error": (
                f"reservation {diagnosis.reservation_key} is {state!r}, not "
                "'releasing'; refusing queued retirement"
            )
        }
    if (
        current.get("session_handle")
        or current.get("cooling_token")
        or current.get("reservation_native_identity_protocol") != RESERVATION_NATIVE_IDENTITY_PROTOCOL
        or "reservation_native_session_id" not in current
        or "reservation_native_identity_error" not in current
        or current.get("reservation_native_identity_error")
        or current.get("reservation_native_session_id") is not None
        or not isinstance(current.get("startup_revision"), int)
    ):
        return {
            "error": (
                f"reservation {diagnosis.reservation_key} lacks qualified handle-less "
                "identity or has a live/cooling native; refusing queued retirement"
            )
        }
    if current.get("reservation_pool_bound") is not False:
        local_host = _default_local_machine()
        worktree = diagnosis.worktree_id
        creating_host = current.get("creating_host")
        probe_project = current.get("allocation_project")
        if (
            not isinstance(worktree, str)
            or not worktree
            or current.get("worktree_ownership") != "created"
            or not isinstance(creating_host, str)
            or not isinstance(local_host, str)
            or not local_host.strip()
            or creating_host.strip().casefold() != local_host.strip().casefold()
            or _reservation_is_remote(current, local_host)
            or not isinstance(probe_project, str)
            or not probe_project
        ):
            return {
                "error": (
                    f"reservation {diagnosis.reservation_key} lacks same-host "
                    "created-worktree provenance; refusing queued pool retirement"
                )
            }
        try:
            present = _default_worktree_directory_present(worktree, project=probe_project)
        except Exception:
            present = None
        if present is not False:
            return {
                "error": (
                    f"worktree {worktree!r} directory is still present or "
                    "indeterminate on disk; refusing queued pool retirement"
                )
            }
    snapshot_fn = getattr(client, "pool_startup_snapshot", None)
    if callable(snapshot_fn):
        snapshot = snapshot_fn(diagnosis.task_id)
        if isinstance(snapshot, dict):
            budget = snapshot.get("budget")
            if isinstance(budget, dict) and budget.get("retry_invocation") is not None:
                return {
                    "error": (
                        f"reservation {diagnosis.reservation_key} has an unresolved "
                        "retry invocation; refusing queued retirement"
                    )
                }
    retired = retire(
        diagnosis.reservation_key,
        exact_absence=True,
        detail=reason,
        conclusion_state="skipped",
        expected_worktree=diagnosis.worktree_id,
        expected_startup_revision=current["startup_revision"],
        require_no_native=True,
    )
    return {"state": retired.get("state") if isinstance(retired, dict) else None}


def repair(diagnosis: Diagnosis, client: DispatchClient, *, reason: str) -> dict[str, Any]:
    """Execute the one supported repair for a confirmed-orphaned task: fail its
    stale reservation (freeing the exclusive key for a fresh attempt) and
    unbind + re-queue the task itself. A no-op for every other verdict, by
    design -- see the module docstring for why this is the only condition
    doctor will act on automatically.

    A task diagnosed ``orphaned_worktree_gone`` that has *already concluded*
    (completed/confirmed/abandoned/dead-lettered -- see
    :data:`agent_dispatch.queue_records.Status.CONCLUDED`) is a distinct,
    narrower case: the task itself must never be re-queued (``yield_task``/
    ``release`` on an already-concluded task is an invalid transition), but its
    stale spawn reservation can still be left permanently stuck in
    ``releasing``, fencing its ``exclusive_key`` forever with nothing left to
    ever revisit it (copilot-extensions#3025). ``resolve_worktree`` having
    already reported this worktree gone (the same positive evidence
    :data:`REPAIRABLE_VERDICT` is built on) is exactly the independent
    absence proof ``fail_spawn(force=True, confirmed_absent=True)`` requires,
    so this path clears only the reservation and explicitly skips the task
    transition rather than attempting and swallowing an invalid one."""
    if diagnosis.verdict != REPAIRABLE_VERDICT:
        return {
            "task_id": diagnosis.task_id,
            "action": "skipped",
            "reason": f"verdict is {diagnosis.verdict!r}, not repairable",
        }
    actions: dict[str, Any] = {"task_id": diagnosis.task_id}
    task_is_terminal = diagnosis.status in Status.CONCLUDED
    reservation_only = task_is_terminal or diagnosis.status == Status.QUEUED
    if diagnosis.reservation_key:
        try:
            retired = (
                _retire_queued_releasing_reservation(diagnosis, client, reason=reason)
                if diagnosis.status == Status.QUEUED
                else None
            )
            if retired is not None:
                actions["reservation"] = retired
            else:
                fail_result = client.fail_spawn(
                    diagnosis.reservation_key,
                    detail=reason,
                    force=reservation_only,
                    confirmed_absent=reservation_only,
                    release_requested=True,
                )
                actions["reservation"] = {"state": fail_result.get("state")}
        except Exception as exc:
            actions["reservation"] = {"error": str(exc)}
    if reservation_only:
        actions["task"] = {
            "skipped": (
                f"status {diagnosis.status!r} is already terminal -- only "
                "the stale reservation was cleared, no task transition attempted"
                if task_is_terminal
                else "status 'queued' is already queued -- only the stale "
                "reservation was cleared, no task transition attempted"
            )
        }
        return actions
    owner = diagnosis.owner or ""
    try:
        if diagnosis.status == "suspended":
            task = client.release(diagnosis.task_id, owner, reason=reason)
        else:
            task = client.yield_task(diagnosis.task_id, owner, note=reason)
        actions["task"] = {"status": task.get("status")}
    except Exception as exc:
        actions["task"] = {"error": str(exc)}
    return actions


def diagnose_many(
    client: DispatchClient,
    tasks: list[dict[str, Any]],
    *,
    check_live_sessions: bool = False,
    stale_lease_seconds: float = DEFAULT_STALE_LEASE_GRACE_SECONDS,
    repair_orphaned: bool = False,
) -> dict[str, Any]:
    """Diagnose (and optionally repair) a batch of tasks -- the shared body
    behind the ``agent-dispatch doctor`` CLI command, extracted so the CLI
    wrapper itself stays a thin arg-resolution shim (see
    ``__main__._cmd_doctor``).

    ``check_live_sessions`` opts into fetching each task's full
    ``list_reservations(task_id=...)`` history and probing per-attempt
    session liveness (see :func:`_reservation_session_liveness`) -- one
    extra HTTP call plus one-or-more bridge probes per task, so it stays
    opt-in rather than the doctor sweep's default behavior.

    Returns the JSON-serializable payload the CLI emits directly:
    ``examined`` / ``diagnoses`` (+ ``repaired`` when ``repair_orphaned``).
    """
    diagnoses = []
    for t in tasks:
        reservations = None
        truncated = False
        if check_live_sessions:
            reservations = client.list_reservations(
                task_id=t.get("id"), limit=_RESERVATION_HISTORY_LIMIT
            )
            truncated = len(reservations) >= _RESERVATION_HISTORY_LIMIT
        if truncated:
            diagnoses.append(
                Diagnosis(
                    task_id=str(t.get("id") or ""),
                    status=str(t.get("status") or ""),
                    verdict=RESERVATION_HISTORY_TRUNCATED_VERDICT,
                    detail=(
                        f"this task's reservation history returned "
                        f"{_RESERVATION_HISTORY_LIMIT} rows (the page limit) -- "
                        "it may be incomplete, so the earlier-attempt-liveness "
                        "check was skipped rather than risk missing a live "
                        "session; investigate this task's attempt count "
                        "directly"
                    ),
                    owner=t.get("owner"),
                )
            )
            continue
        diagnoses.append(
            diagnose(
                t,
                stale_lease_grace_seconds=stale_lease_seconds,
                # An explicit, call-time module-attribute lookup (not
                # diagnose's own default parameter, which -- like any Python
                # default -- binds once at def-time): this is what makes
                # `monkeypatch.setattr(doctor, "resolve_worktree", ...)`
                # actually take effect for callers of this function.
                resolve=resolve_worktree,
                reservations=reservations,
                local_session_verdict=_default_local_session_verdict,
                fleet_session_verdict=_default_fleet_session_verdict,
            )
        )
    payload: dict[str, Any] = {
        "examined": len(diagnoses),
        "diagnoses": [d.as_dict() for d in diagnoses],
    }
    if repair_orphaned:
        payload["repaired"] = [
            repair(d, client, reason=f"agent-dispatch doctor: {d.detail}")
            for d in diagnoses
            # `--task` intentionally fetches a task of *any* status (unlike
            # the repo/label sweep, which is pre-filtered to
            # EXAMINED_STATUSES). A concluded task (completed/confirmed/
            # abandoned/dead_letter) whose old worktree happens to resolve as
            # gone is now also handed to `repair()` -- which, for exactly
            # that concluded-status case, clears only the stale reservation
            # (never attempting the invalid `yield_task`/`release` task
            # transition; see `repair()`'s own concluded-status branch,
            # copilot-extensions#3025) or a `queued` task whose confirmed-absent
            # worktree is still held by a stale `releasing` reservation. Any
            # other non-examined, non-concluded status (e.g. `proposed`, which
            # has no owner/reservation to repair) stays excluded.
            if d.verdict == REPAIRABLE_VERDICT
            and (
                d.status in EXAMINED_STATUSES
                or d.status in Status.CONCLUDED
                or d.status == Status.QUEUED
            )
        ]
    return payload


def find_stuck_queued_reservations(
    client: DispatchClient,
    *,
    repo: str | None = None,
    label: str | None = None,
    limit: int = 200,
) -> list[Diagnosis]:
    """Find ``queued`` tasks whose latest spawn reservation genuinely
    ``FAILED`` -- the class of stuck task :func:`diagnose`'s bounded
    repo/label sweep structurally cannot see, since ``EXAMINED_STATUSES``
    deliberately excludes ``queued`` (a large backlog would otherwise
    consume the sweep's own ``limit`` before any claimed/started/suspended
    row is examined).

    This queries
    ``GET /spawn-reservations?state=failed&task_status=queued&latest_only=true``
    directly -- a **separate**, reservation-state-filtered, independently-
    limited query that never competes with the task sweep's own budget.
    Two server-side filters keep the whole bounded ``limit`` spent on
    actual candidates: ``latest_only`` restricts the result to each task's
    single highest-attempt reservation row (without it, a retried task's
    older, already-superseded failed attempts could crowd the limit), and
    ``task_status="queued"`` excludes a non-queued task's current ``FAILED``
    reservation (a completed/abandoned/dead-lettered task's last failed
    attempt is not interesting here, but would otherwise consume the same
    budget ahead of an actually-still-queued task further back in the
    newest-first ordering). For each matching reservation it fetches the
    owning task (``GET /tasks/{id}``, the one endpoint that actually
    attaches ``spawn_reservation`` -- the bulk ``GET /tasks`` list endpoint
    does not, which is why this cannot simply filter an already-fetched
    task list) and reports it only when that task is still ``queued``
    **and** this is still its *current* (latest) reservation -- a defense-
    in-depth re-check in case a fresh attempt was reserved between the two
    queries above. The fetched reservation's own ``state`` is re-checked
    too (still required to be ``FAILED``), since an operator's
    ``reservations rearm`` can race in the same window -- same key, same
    queued task, but the state moved on (``failed`` -> ``rearmed``) and it
    is no longer stuck.
    """
    diagnoses = []
    reservations = client.list_reservations(
        state=SpawnState.FAILED,
        repo=repo,
        label=label,
        task_status="queued",
        latest_only=True,
        limit=limit,
    )
    for res in reservations:
        task_id = res.get("task_id")
        if not task_id:
            continue
        try:
            task = client.get(task_id)
        except DispatchError as exc:
            if exc.status_code != 404:
                raise
            log.debug(
                "find_stuck_queued_reservations: task %s no longer exists; "
                "skipping",
                task_id,
            )
            continue
        if task.get("status") != "queued":
            continue
        current = task.get("spawn_reservation") or {}
        if current.get("key") != res.get("key"):
            continue  # superseded by a newer attempt -- not stuck anymore
        if current.get("state") != SpawnState.FAILED:
            # Same reservation key, but its state moved on since the list
            # query above -- e.g. an operator's `reservations rearm` raced
            # in between (failed -> rearmed), still queued, same key. No
            # longer actually stuck.
            continue
        diagnoses.append(diagnose(task))
    return diagnoses


def find_stranded_releasing_reservations(
    client: DispatchClient,
    *,
    repo: str | None = None,
    label: str | None = None,
    limit: int = 200,
    check_live_sessions: bool = False,
    stale_lease_seconds: float = DEFAULT_STALE_LEASE_GRACE_SECONDS,
    repair_orphaned: bool = False,
) -> dict[str, Any]:
    """Find ``queued`` tasks whose latest spawn reservation is ``RELEASING``
    and run them through :func:`diagnose_many` (with optional repair) as an
    independently bounded sweep that never competes with ``EXAMINED_STATUSES``."""
    matched: list[dict[str, Any]] = []
    reservations = client.list_reservations(
        state=SpawnState.RELEASING,
        repo=repo,
        label=label,
        task_status="queued",
        latest_only=True,
        limit=limit,
    )
    for res in reservations:
        task_id = res.get("task_id")
        if not task_id:
            continue
        try:
            task = client.get(task_id)
        except DispatchError as exc:
            if exc.status_code != 404:
                raise
            log.debug(
                "find_stranded_releasing_reservations: task %s no longer exists; skipping",
                task_id,
            )
            continue
        if task.get("status") != "queued":
            continue
        current = task.get("spawn_reservation") or {}
        if current.get("key") != res.get("key"):
            continue
        if current.get("state") != SpawnState.RELEASING:
            continue
        matched.append(task)
    if not matched:
        return {"examined": 0, "diagnoses": [], **({"repaired": []} if repair_orphaned else {})}
    return diagnose_many(
        client,
        matched,
        check_live_sessions=check_live_sessions,
        stale_lease_seconds=stale_lease_seconds,
        repair_orphaned=repair_orphaned,
    )


def merge_queued_reservation_sweeps(
    client: DispatchClient,
    payload: dict[str, Any],
    *,
    repo: str,
    label: str | None = None,
    limit: int = 200,
    check_live_sessions: bool = False,
    stale_lease_seconds: float = DEFAULT_STALE_LEASE_GRACE_SECONDS,
    repair_orphaned: bool = False,
) -> None:
    """Append stuck FAILED and stranded RELEASING queued-task sweeps into ``payload``."""
    stuck_queued = find_stuck_queued_reservations(
        client, repo=repo, label=label, limit=limit
    )
    if stuck_queued:
        payload["examined"] += len(stuck_queued)
        payload["diagnoses"].extend(d.as_dict() for d in stuck_queued)
    releasing_queued = find_stranded_releasing_reservations(
        client,
        repo=repo,
        label=label,
        limit=limit,
        check_live_sessions=check_live_sessions,
        stale_lease_seconds=stale_lease_seconds,
        repair_orphaned=repair_orphaned,
    )
    if releasing_queued["examined"]:
        payload["examined"] += releasing_queued["examined"]
        payload["diagnoses"].extend(releasing_queued["diagnoses"])
        if repair_orphaned and releasing_queued.get("repaired"):
            payload.setdefault("repaired", []).extend(releasing_queued["repaired"])
