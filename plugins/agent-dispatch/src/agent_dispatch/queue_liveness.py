"""``TaskQueue`` mixin: liveness reconciliation, orphan reaping, and backlog health.

Extracted mechanically from :mod:`agent_dispatch.queue` to control that
module's size. The methods and constants below move verbatim, with no behavior
change, into a sibling mixin composed back into ``TaskQueue``.

:class:`LivenessMixin` is composed into :class:`agent_dispatch.queue.TaskQueue`
via multiple inheritance; it relies on ``self._connect()``, ``self._now()``,
``self._canonical_repo()``, and ``self._audit()`` from that class and is not
usable standalone.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, cast

from .queue_records import SpawnState, Status
from .queue_spawn_cooling import probed_bodies

if TYPE_CHECKING:
    from .queue import TaskQueue

#: Upper bound on concurrent per-task liveness probes across ALL
#: :meth:`LivenessMixin.reconcile_liveness` passes, not just one pass. Each
#: probe is a blocking subprocess/SSH call (``tracking.liveness_verdict`` et
#: al, 3-6s timeout); running them concurrently bounds a pass's wall-clock
#: cost by the slowest single probe rather than the sum of every held task's
#: timeout budget. The cap keeps a large held backlog from spawning dozens of
#: simultaneous bridge/SSH subprocesses at once.
#:
#: Deliberately a single **shared, process-wide** executor (below) rather
#: than one created per call: the coordinator's GC loop runs each pass under
#: ``asyncio.wait_for(asyncio.to_thread(...), timeout=cycle_timeout)``
#: (``coordinator_loops._run_supervised_cycle``), and that timeout does NOT
#: cancel the underlying thread -- a hung/slow pass keeps running in the
#: background even after the loop reports it as timed out and starts a new
#: cycle. A per-call executor would let overlapping passes each spin up
#: their own ``_LIVENESS_PROBE_CONCURRENCY`` workers, multiplying concurrent
#: probe threads well past the intended cap under exactly the failure mode
#: this fix exists to bound. A shared executor keeps total in-flight probes
#: capped regardless of how many passes happen to overlap.
_LIVENESS_PROBE_CONCURRENCY = 8
_probe_executor_lock = threading.Lock()
_probe_executor: ThreadPoolExecutor | None = None


def _get_probe_executor() -> ThreadPoolExecutor:
    global _probe_executor
    if _probe_executor is None:
        with _probe_executor_lock:
            if _probe_executor is None:
                _probe_executor = ThreadPoolExecutor(
                    max_workers=_LIVENESS_PROBE_CONCURRENCY,
                    thread_name_prefix="liveness-probe",
                )
    return _probe_executor


class LivenessMixin:
    """Liveness, orphan-reaping, and backlog-health methods for
    :class:`TaskQueue`."""

    if TYPE_CHECKING:
        def _connect(self) -> sqlite3.Connection: ...
        def _now(self, now: float | None) -> float: ...
        def _canonical_repo(self, repo: str | None) -> str | None: ...
        _audit: Callable[..., None]

    def recover_expired_leases(self, *, now: float | None = None) -> int:
        """Deprecated compatibility shim -- now runs a **liveness** GC pass.

        The recovery trigger moved from wall-clock lease expiry to worker
        liveness (see :meth:`reconcile_liveness`). This method is retained so the
        ``POST /recover`` route and any external caller keep working, but it no
        longer requeues on elapsed time: it requeues only tasks whose owner is
        **confirmed gone**. Returns the number requeued.
        """
        return self.reconcile_liveness(now=now)["requeued"]

    #: Liveness verdicts a reconcile acts on (mirror of ``tracking`` constants,
    #: duplicated here so the engine takes no import dependency on the resolver).
    LIVENESS_LIVE = "live"
    LIVENESS_GONE = "gone"
    LIVENESS_UNKNOWN = "unknown"
    #: A held task requeued this many times by GC (owner kept going gone) is
    #: retired to the terminal ``dead_letter`` state instead of churning forever.
    DEFAULT_MAX_ATTEMPTS = 5

    @staticmethod
    def _active_headless_handle(conn: sqlite3.Connection, task_id: str) -> str | None:
        """The ``session_handle`` of the task's live headless spawn reservation,
        or ``None`` when the task has no active/cold headless reservation.

        Mirrors :meth:`agent_dispatch.queue.TaskQueue._has_headless_reservation`'s
        query, but returns the handle itself (not a boolean) so the caller can
        decode it into a local- or fleet-body liveness probe. A task with no
        headless reservation at all (e.g. a manually/interactively embodied one,
        once the interactive-embodiment transaction lands) falls through to the
        worktree-keyed CLI resolver below instead.
        """
        row = conn.execute(
            "SELECT session_handle FROM spawn_reservations"
            " WHERE task_id = ? AND state IN (?, ?) AND"
            " (session_handle LIKE 'local-body:%' OR"
            " session_handle LIKE 'fleet-body:%')"
            " ORDER BY attempt DESC LIMIT 1",
            (task_id, SpawnState.SPAWNED, SpawnState.COLD),
        ).fetchone()
        return row["session_handle"] if row is not None else None

    def reconcile_liveness(
        self,
        resolver: Callable[[str, str | None, str | None], str] | None = None,
        *,
        max_attempts: int | None = None,
        now: float | None = None,
        headless_local_verdict: Callable[[str], str] | None = None,
        headless_fleet_verdict: Callable[[str, str], str] | None = None,
    ) -> dict[str, int]:
        """Garbage-collect held tasks by reconciling them against **owner-session
        liveness** -- the recovery mechanism that replaces time-based lease expiry.

        For each ``claimed``/``started`` task the owner's liveness is resolved to a
        tri-state verdict and acted on:

        - ``live``    -> leave it (the *same* owner still holds it, no matter how
          long -- there is **no** wall-clock expiry).
        - ``gone``    -> **fenced** transition (owner confirmed gone).
          An ordinary hosted task that already recorded its native owner is
          suspended with that ownership intact: a stopped process does not
          retire its conversation. Its unfinished claim or missing native
          binding is retained for explicit reconciliation. Other **headless** bodies (a fleet/local
          spawn-reservation owns them -- see
          :meth:`_active_headless_handle`) keeps the pre-existing behavior
          unchanged: requeue, or ``dead_letter`` past ``max_attempts``. A
          **CLI-embodied** ``started`` task (no headless reservation owns it) is
          instead auto-transitioned to ``suspended`` -- it never silently
          requeues/dead-letters out from under a durable interactive worktree,
          and an operator (or the interactive-embodiment transaction) can
          :meth:`resume` it into a fresh session. A ``claimed`` (not yet
          ``started``) CLI-embodied task has no ``suspend`` transition defined
          (see ``task_state_machine.py``), so it keeps the pre-existing
          requeue/dead-letter behavior too. A restricted provider incarnation
          instead retains its claim and native identity for explicit repair;
          its immutable physical binding cannot adopt a replacement generation.
        - ``unknown`` -> leave it (resolver couldn't tell, or identity not captured
          yet -- degrade safe; never requeue on ignorance).

        The last verdict is persisted to ``last_liveness`` so the buildup metric
        can classify held tasks without re-probing the bridge.

        ``resolver`` is ``(worktree, machine, owner_session_id) -> verdict``, used
        only for a task with **no** headless reservation (a CLI-embodied or
        not-yet-identifiable owner); the default shells
        :func:`tracking.liveness_verdict` (worktree-keyed, against the bridge's
        interactive live-sessions registry). ``headless_local_verdict`` /
        ``headless_fleet_verdict`` probe a headless body directly by its captured
        bridge session id; the defaults shell :func:`agent_dispatch.embody
        .local_body_verdict` / :func:`agent_dispatch.embody.fleet_body_verdict` --
        the same direct body-liveness probes the supervisor's own headless
        recovery paths already use, so this introduces no new liveness
        vocabulary. All are injectable so tests drive verdicts deterministically
        and the engine itself stays subprocess-free.

        **Concurrency contract:** ``resolver``, ``headless_local_verdict``, and
        ``headless_fleet_verdict`` are invoked concurrently, on worker threads
        from a shared executor (not sequentially, and not on the calling
        thread) -- probing N held tasks costs roughly the slowest single call
        when N is at or below the shared executor's worker cap
        (``_LIVENESS_PROBE_CONCURRENCY``); a larger backlog's wall-clock cost
        scales in batches of that cap rather than growing with the full sum
        of every held task's timeout. A caller-supplied callable must
        therefore be safe to call from multiple threads at once: no
        thread-local state, no assumptions about running on an asyncio event
        loop thread, and no re-entrant calls back into this (or another)
        ``TaskQueue``'s connection. The built-in defaults (subprocess-based
        bridge/SSH probes) already satisfy this; they open no shared state
        across calls.

        **Fencing:** liveness is probed **outside** the write lock, then each gone
        task is transitioned under a short transaction with a conditional update
        on ``(id, status, owner_session_id, generation)`` -- so if the owner
        registered, resumed, completed, or the task was re-claimed between probe
        and write, the update **no-ops** (no double-execution, no clobber).

        Returns counts: ``checked``/``live``/``gone``/``unknown``/``requeued``/
        ``dead_lettered``/``suspended``.
        """
        if resolver is None:
            from . import tracking

            def resolver(worktree: str, machine: str | None, owner_session_id: str | None) -> str:
                return tracking.liveness_verdict(
                    worktree, machine=machine, owner_session_id=owner_session_id
                )
        if headless_local_verdict is None:
            from .spawn_factories import _default_local_body_verdict

            headless_local_verdict = _default_local_body_verdict
        if headless_fleet_verdict is None:
            from .spawn_factories import _default_fleet_verdict

            headless_fleet_verdict = _default_fleet_verdict
        from .spawn_factories import _parse_fleet_body_handle, _parse_local_body_handle

        cap = self.DEFAULT_MAX_ATTEMPTS if max_attempts is None else max_attempts
        ts = self._now(now)
        counts = {
            "checked": 0,
            "live": 0,
            "gone": 0,
            "unknown": 0,
            "requeued": 0,
            "dead_lettered": 0,
            "suspended": 0,
        }
        with self._connect() as conn:
            # One read transaction spans the held read, handle lookups and body
            # snapshots, so a replacement published mid-snapshot cannot pair an
            # old probed handle with the replacement's reservation. It ends
            # before any probe runs.
            conn.execute("BEGIN")
            # The wake snapshot is taken before probing: a wake delivered while
            # a probe runs resumes the native, so its stale verdict is unusable.
            # Standing charters retain their attached owner until its native
            # owner releases or settles it; finite recovery never rewrites them.
            held = conn.execute(
                "SELECT t.id, t.owner, t.owner_session_id, t.generation, t.attempts,"
                " t.status, t.wake_operation_id, w.status AS wake_status"
                " FROM tasks t LEFT JOIN wake_outbox w ON w.id = t.wake_operation_id"
                " WHERE t.status IN (?, ?) AND t.kind IS NOT 'standing-charter'",
                (Status.CLAIMED, Status.STARTED),
            ).fetchall()
            # Phase 1 (fast, DB-only): classify each held task by which probe
            # applies, using the shared connection -- read-only, no write lock,
            # so this snapshot stays consistent with the held-task read above.
            specs = []
            bodies: dict[str, frozenset[tuple[str, str | None, int | None]]] = {}
            from .core_v2.bridge_sync import is_core_v2_managed_task
            from .queue_pool_placement import pool_assignment

            for row in held:
                if is_core_v2_managed_task(conn, row["id"]):
                    continue
                if row["owner"] is None and pool_assignment(conn, row["id"]) is not None:
                    continue
                machine, _sep, worktree = (row["owner"] or "").partition("/")
                handle = self._active_headless_handle(conn, row["id"])
                local_sid = _parse_local_body_handle(handle)
                fleet = _parse_fleet_body_handle(handle)
                specs.append((row, local_sid, fleet, worktree, machine))
                bodies[row["id"]] = probed_bodies(conn, row["id"])
            conn.execute("COMMIT")

        def _probe(
            spec: tuple[sqlite3.Row, str | None, tuple[str, str] | None, str, str],
        ) -> tuple[sqlite3.Row, str, bool]:
            row, local_sid, fleet, worktree, machine = spec
            if local_sid is not None:
                return row, headless_local_verdict(local_sid), False
            if fleet is not None:
                host, bridge_sid = fleet
                return row, headless_fleet_verdict(host, bridge_sid), False
            if not worktree:
                return row, self.LIVENESS_UNKNOWN, True
            return (
                row,
                resolver(worktree, machine or None, row["owner_session_id"]),
                True,
            )

        # Phase 2: the actual liveness probes are blocking subprocess/SSH calls,
        # each with its own multi-second timeout (`tracking.liveness_verdict`:
        # 3-6s). Running them concurrently (not one after another) bounds this
        # pass's wall-clock cost by the slowest single probe rather than the sum
        # of every held task's timeout -- previously, a large-enough held
        # backlog could serially exceed the loop's cycle_timeout, and because
        # verdicts were only written after *every* probe finished, a mid-loop
        # timeout meant none of that cycle's transitions landed at all. That
        # was the exact mechanism letting `held_unknown` tasks and cold
        # reservations pile up unreaped indefinitely.
        probed: list[
            tuple[str, str, str | None, int, int, str, bool, tuple[str | None, str | None]]
        ] = []
        if specs:
            pool = _get_probe_executor()
            for row, verdict, cli_embodied in pool.map(_probe, specs):
                counts["checked"] += 1
                counts[verdict] = counts.get(verdict, 0) + 1
                probed.append(
                    (
                        row["id"], verdict, row["owner_session_id"],
                        row["generation"], row["attempts"], row["status"],
                        cli_embodied, (row["wake_operation_id"], row["wake_status"]),
                    )
                )
        if not probed:
            return counts
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for (
                task_id, verdict, owner_session_id, generation, attempts, status, cli_embodied,
                wake_snapshot,
            ) in probed:
                # Persist the last verdict for the buildup metric (fenced on the
                # generation so a re-claim mid-pass isn't tagged with a stale beat).
                conn.execute(
                    "UPDATE tasks SET last_liveness = ? WHERE id = ? AND generation = ?"
                    " AND status IN (?, ?)",
                    (verdict, task_id, generation, Status.CLAIMED, Status.STARTED),
                )
                if verdict != self.LIVENESS_GONE:
                    continue
                restricted = conn.execute(
                    "SELECT 1 FROM spawn_reservations s JOIN tasks t ON t.id=s.task_id "
                    "WHERE s.task_id=? AND t.generation=? AND s.driver='restricted-bridge' "
                    "AND s.state IN (?,?,?,?) AND t.owner='dispatch-' || s.key "
                    "AND (s.agent_info IS NULL OR json_extract(s.agent_info,'$.task_generation')=t.generation) "
                    "LIMIT 1",
                    (task_id, generation, SpawnState.RESERVING, SpawnState.SPAWNED,
                     SpawnState.COLD, SpawnState.RELEASING),
                ).fetchone()
                if restricted:
                    continue
                retained = conn.execute(
                    "SELECT driver FROM spawn_reservations WHERE task_id=?"
                    " AND state IN (?,?,?,?) ORDER BY attempt DESC LIMIT 1",
                    (task_id, SpawnState.RESERVING, SpawnState.SPAWNED,
                     SpawnState.COLD, SpawnState.RELEASING),
                ).fetchone()
                ordinary_native = (
                    retained is not None and retained["driver"] == "ordinary-bridge"
                )
                if ordinary_native and (not owner_session_id or status != Status.STARTED):
                    continue
                if ordinary_native and tuple(conn.execute(
                    "SELECT t.wake_operation_id, w.status FROM tasks t"
                    " LEFT JOIN wake_outbox w ON w.id = t.wake_operation_id WHERE t.id = ?",
                    (task_id,),
                ).fetchone()) != wake_snapshot:
                    continue
                # A current wake still being delivered to the same ordinary
                # native is how the Bridge resumes it (e.g. a rejected
                # submission); suspending here would fence that wake stale.
                if ordinary_native and conn.execute(
                    "SELECT 1 FROM tasks t JOIN wake_outbox w ON w.id = t.wake_operation_id"
                    " WHERE t.id = ? AND t.status = ? AND t.generation = ?"
                    " AND t.owner_session_id = ? AND w.task_id = t.id"
                    " AND w.generation = t.generation AND w.owner = t.owner"
                    " AND w.owner_session_id = t.owner_session_id"
                    " AND w.pool_recovery_revision IS NULL"
                    " AND w.status IN ('pending', 'delivering') LIMIT 1",
                    (task_id, Status.STARTED, generation, owner_session_id),
                ).fetchone():
                    continue
                suspend = (cli_embodied or ordinary_native) and status == Status.STARTED
                if suspend:
                    to_status = Status.SUSPENDED
                else:
                    to_status = Status.ABANDONED if attempts >= cap else Status.QUEUED
                owner_clause = (
                    "owner_session_id = ?"
                    if owner_session_id is not None
                    else "owner_session_id IS NULL"
                )
                params: list[object] = [to_status, ts]
                if to_status == Status.QUEUED:
                    # requeue: clear ownership + identity, bump attempts
                    set_sql = (
                        "status = ?, updated_at = ?, owner = NULL,"
                        " owner_session_id = NULL, lease_expires_at = NULL,"
                        " attempts = attempts + 1"
                    )
                elif to_status == Status.SUSPENDED:
                    # auto-suspend: preserve owner/owner-session identity (a
                    # resume -- e.g. a fresh interactive-embodiment session --
                    # rebinds it) but clear the now-meaningless lease/liveness
                    # AND activity fields, exactly like the manual
                    # TaskQueue.suspend() path (which clears them for free via
                    # `_transition`'s generic "leaving the held lifecycle"
                    # rule -- this raw-SQL auto-suspend path must match it
                    # explicitly, or a stale headless beat can keep a
                    # confirmed-gone CLI task showing LIVE, PR #2913 review).
                    set_sql = (
                        "status = ?, updated_at = ?, lease_expires_at = NULL,"
                        " last_liveness = NULL, activity = NULL,"
                        " activity_updated_at = NULL"
                    )
                else:
                    set_sql = (
                        "status = ?, updated_at = ?, completed_at = ?,"
                        " owner = NULL, owner_session_id = NULL,"
                        " lease_expires_at = NULL"
                    )
                    params.append(ts)
                sql = (
                    f"UPDATE tasks SET {set_sql} WHERE id = ? AND status IN (?, ?)"  # noqa: S608 (set_sql is a constant; all values parameterized)
                    f" AND generation = ? AND {owner_clause}"
                )
                params += [task_id, Status.CLAIMED, Status.STARTED, generation]
                if owner_session_id is not None:
                    params.append(owner_session_id)
                cur = conn.execute(sql, params)
                if cur.rowcount:
                    if to_status == Status.QUEUED:
                        note = "owner-gone"
                    elif to_status == Status.SUSPENDED:
                        kind = "ordinary native" if ordinary_native else "CLI-embodied"
                        note = f"owner-gone: auto-suspended ({kind} session ended)"
                        # The probe proved this body gone: park its reservation
                        # in the same transaction, or it keeps holding a lane.
                        # A wake that settled while the probe ran may have
                        # resumed the body; its gone verdict cannot cool it.
                        from .queue_spawn_cooling import cool_gone_owner_bodies
                        if tuple(conn.execute(
                            "SELECT t.wake_operation_id, w.status FROM tasks t"
                            " LEFT JOIN wake_outbox w ON w.id = t.wake_operation_id"
                            " WHERE t.id = ?",
                            (task_id,),
                        ).fetchone()) == wake_snapshot and cool_gone_owner_bodies(
                            cast("TaskQueue", self), conn, task_id, ts,
                            probed_handle=not cli_embodied,
                            probed=bodies.get(task_id, frozenset()),
                        ):
                            note += "; reservation cold"
                    else:
                        note = "owner-gone: abandoned (max attempts exhausted)"
                    self._audit(
                        conn,
                        task_id,
                        ts=ts,
                        from_status=Status.STARTED,
                        to_status=to_status,
                        note=note,
                    )
                    if to_status == Status.QUEUED:
                        counts["requeued"] += 1
                    elif to_status == Status.SUSPENDED:
                        counts["suspended"] += 1
                    else:
                        counts["dead_lettered"] += 1
            conn.execute("COMMIT")
        return counts

    def reap_orphaned_targets(
        self,
        live_worktrees: set[str] | None,
        *,
        machine: str,
        grace_secs: float,
        now: float | None = None,
    ) -> dict[str, int]:
        """Abandon **unowned** (proposed/queued) tasks pinned to a target worktree
        on ``machine`` that is no longer live.

        :meth:`reconcile_liveness` only recovers *owned* held tasks against their
        owner's session liveness; an **unowned** proposed/queued task has no owner,
        so nothing ever reaps it -- pinned (``--target-worktree``) to a worktree
        that was later pruned, it lingers forever. That is the context-handoff
        leak: a stored handoff whose live-cutover never completed (or a fallback
        the operator never resumed) accumulates one dead task per session. This
        closes it.

        ``live_worktrees`` is the set of worktree ids currently **live** on
        ``machine`` (e.g. ``agent-worktrees list --tracking-status active``). A
        task is reaped iff ALL hold:

        - status is ``proposed`` or ``queued`` (unowned -- no worker holds it);
        - ``target_machine`` case-insensitively equals ``machine`` (we only judge
          against a live-worktree set we actually have -- a task targeting another
          machine is that coordinator's to reap);
        - ``target_worktree`` is set and **not** in ``live_worktrees``;
        - it is older than ``grace_secs`` (a just-created handoff whose successor
          hasn't started yet is never reaped -- mirrors the liveness GC's refusal
          to act on a claim/register race).

        **Degrade safe:** ``live_worktrees is None`` (the caller's probe failed)
        reaps nothing -- never act on ignorance, exactly like the ``unknown``
        liveness verdict. **Fenced:** each abandon is conditional on ``(id,
        status, generation)``, so a task claimed/consumed between the read and the
        write no-ops (no clobber of freshly-picked-up work).

        Returns counts: ``checked`` / ``orphaned`` / ``reaped``.
        """
        counts = {"checked": 0, "orphaned": 0, "reaped": 0}
        if live_worktrees is None:
            return counts
        ts = self._now(now)
        cutoff = ts - max(0.0, grace_secs)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, target_worktree, generation, status FROM tasks"
                " WHERE status IN (?, ?)"
                "  AND target_worktree IS NOT NULL"
                "  AND target_machine IS NOT NULL"
                "  AND lower(target_machine) = lower(?)"
                "  AND created_at < ?",
                (Status.PROPOSED, Status.QUEUED, machine, cutoff),
            ).fetchall()
        victims: list[tuple[str, int, str]] = []
        for row in rows:
            counts["checked"] += 1
            if row["target_worktree"] in live_worktrees:
                continue
            counts["orphaned"] += 1
            victims.append((row["id"], row["generation"], row["status"]))
        if not victims:
            return counts
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for task_id, generation, status in victims:
                cur = conn.execute(
                    "UPDATE tasks SET status = ?, updated_at = ?, completed_at = ?,"
                    " owner = NULL, lease_expires_at = NULL"
                    " WHERE id = ? AND status = ? AND generation = ?",
                    (Status.ABANDONED, ts, ts, task_id, status, generation),
                )
                if cur.rowcount:
                    self._audit(
                        conn,
                        task_id,
                        ts=ts,
                        from_status=status,
                        to_status=Status.ABANDONED,
                        note="orphaned: target worktree no longer live",
                    )
                    counts["reaped"] += 1
            conn.execute("COMMIT")
        return counts

    def backlog_health(
        self, *, repo: str | None = None, now: float | None = None
    ) -> dict[str, float | int | None]:
        """A queryable **buildup** signal: how much work is waiting to drain.

        In a healthy system tasks are short-lived; a growing, undraining backlog
        is a system-health signal that warrants attention (see the vision's
        *buildup-is-a-health-signal*). This surfaces the raw numbers -- it takes
        **no** action (escalate-or-demote is a consumer policy, not the
        engine). Reports, scoped to ``repo`` when given:

        - ``queued`` / ``proposed`` / ``held`` / ``suspended`` /
          ``dead_letter`` -- counts by phase.
        - ``oldest_queued_age`` -- seconds the oldest ``queued`` task has waited
          (``None`` when empty), the clearest "is it draining?" beat.
        - ``held_live`` / ``held_gone`` / ``held_unknown`` -- held tasks broken out
          by the **last GC liveness verdict** (a held task not yet reconciled
          counts as ``unknown``). A ``gone`` owner is requeued immediately, so the
          real backlog signal is ``held_live`` -- a live owner that has stopped
          progressing.
        - ``oldest_held_live_age`` -- seconds since the oldest **live**-owned held
          task last made progress (``last_seen_at``), i.e. the *stuck-but-alive*
          signal Q2 says buildup should surface (``None`` when none).
        """
        repo = self._canonical_repo(repo)
        ts = self._now(now)
        where_repo = " AND repo = ?" if repo is not None else ""
        args: tuple[object, ...] = (repo,) if repo is not None else ()
        with self._connect() as conn:

            def _count(status: str) -> int:
                return int(conn.execute(
                    f"SELECT COUNT(*) FROM tasks WHERE status = ?{where_repo}",  # noqa: S608 (constant clause; parameterized)
                    (status, *args),
                ).fetchone()[0])

            queued = _count(Status.QUEUED)
            proposed = _count(Status.PROPOSED)
            suspended = _count(Status.SUSPENDED)
            dead_letter = _count(Status.DEAD_LETTER)
            held_rows = conn.execute(
                "SELECT last_liveness, last_seen_at FROM tasks"  # noqa: S608 (constant clause; parameterized)
                f" WHERE status IN (?, ?){where_repo}",
                (Status.CLAIMED, Status.STARTED, *args),
            ).fetchall()
            oldest = conn.execute(
                f"SELECT MIN(created_at) FROM tasks WHERE status = ?{where_repo}",  # noqa: S608 (constant clause; parameterized)
                (Status.QUEUED, *args),
            ).fetchone()[0]
        held_live = held_gone = held_unknown = 0
        oldest_live_seen: float | None = None
        for row in held_rows:
            verdict = row["last_liveness"]
            if verdict == self.LIVENESS_LIVE:
                held_live += 1
                seen = row["last_seen_at"]
                if seen is not None and (oldest_live_seen is None or seen < oldest_live_seen):
                    oldest_live_seen = seen
            elif verdict == self.LIVENESS_GONE:
                held_gone += 1
            else:  # unknown or not-yet-reconciled (NULL)
                held_unknown += 1
        return {
            "queued": queued,
            "proposed": proposed,
            "held": len(held_rows),
            "suspended": suspended,
            "held_live": held_live,
            "held_gone": held_gone,
            "held_unknown": held_unknown,
            "dead_letter": dead_letter,
            "oldest_queued_age": round(ts - oldest, 3) if oldest is not None else None,
            "oldest_held_live_age": (
                round(ts - oldest_live_seen, 3) if oldest_live_seen is not None else None
            ),
        }
