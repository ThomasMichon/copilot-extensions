"""Database live-session, ownership, and inbox helpers."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from .db_core import (
    LIVE_SESSION_PURGE_SECONDS,
    LIVE_SESSION_STALE_SECONDS,
    live_session_is_fresh,
    local_pid_alive,
)
from .db_live_session_aliases import (
    CANONICAL_SESSION_SQL as _CANON,
    MESSAGE_TARGET_SQL,
    PROCESS_START_TOLERANCE_SECONDS,
    register_live_session_atomic,
)
from .db_live_controls import LiveControlsMixin
from .runtime_custody import RuntimeAdmission, RuntimeCustodyError, admission_document
from .served_live_sessions import note_served

if TYPE_CHECKING:
    from .db import Database
    from .live_producer_events import ProducerFold

LIVE_MESSAGE_DELIVERIES = {"queue", "steer", "interrupt"}


def _validate_live_message_delivery(delivery: str | None) -> str:
    value = delivery or "queue"
    if value not in LIVE_MESSAGE_DELIVERIES:
        raise ValueError(f"unsupported live-message delivery: {value!r}")
    return value


def _live_message_association(kind: str, admission: RuntimeAdmission | None) -> str | None:
    if admission is not None and kind.casefold().startswith("control:"):
        raise RuntimeCustodyError("Associated controls require qualified control handoff admission")
    return admission_document(admission)


class _LiveSessionsMixin(LiveControlsMixin):
    """Extension-backed live-session registry and delivery helpers."""

    def register_live_session(
        self,
        session_id: str,
        *,
        machine: str | None,
        cwd: str | None,
        worktree_id: str | None,
        repo: str | None,
        branch: str | None,
        pid: int | None,
        role: str | None,
        now: float,
        driven_by: str | None = None, venue: str | None = None,
        process_started_at: float | None = None, clear_targeting_metadata: bool = False,
        local_machine: str | None = None, expected_head_session_id: str | None = None,
        head_lookup: Any = None, producer_folds: list[ProducerFold] | None = None,
        preparing_fold: Callable[[ProducerFold], None] | None = None,
    ) -> str:
        """Insert or refresh a live interactive-session registration (upsert).

        Atomic, and respects the two #2912 primitives in a single statement (so
        no register-after-check window, even against a second process):

        * **Ownership reservation** -- a *new* registration for a worktree is
          refused when a fresh owned-ACP :meth:`reserve_worktree_ownership`
          reservation holds it (an active owned session already controls the
          worktree). This is the ``registration must respect the reservation``
          half of #2912. A reservation whose owning session is no longer active
          (or absent) does not block.
        * **Terminal ``taken-over``** -- a heartbeat re-register is refused when
          the existing row is ``taken-over`` (a killed predecessor cannot
          resurrect itself via a late heartbeat). Lease-lapsed ``expired`` rows
          still revive normally.

        ``venue`` is an opaque, caller-supplied JSON string describing where a
        remote-venue CLI-mode session actually lives and how to reattach to it
        (``{"kind","target","mux_session_name"}``) -- ``None`` for the ordinary
        local case. Never interpreted here; carried through for
        reattach/observation guidance to read later
        (agent-bridge-cli-mode-sessions Phase 4).

        Returns the resulting registration status: ``'live'`` on a successful
        insert/refresh, or a rejection reason -- ``'reserved'`` (an owned ACP
        reservation holds the worktree), ``'taken-over'`` (this id was taken
        over) or ``'incarnation_mismatch'`` (the pid or process start it reports
        contradicts the row it would update, or -- through a renamed id's alias
        -- its machine does: a stale heartbeat can't overwrite the successor).
        The route maps a rejection to HTTP 409.

        The upsert, the CLI-mode reservation claim and a same-process rollover
        (alias insertion + predecessor deletion) commit in one transaction, so
        a concurrent deregistration can't strand a half-rolled-over successor.
        """
        status = register_live_session_atomic(
            self, session_id, machine=machine, cwd=cwd, worktree_id=worktree_id,
            repo=repo, branch=branch, pid=pid, role=role, now=now, driven_by=driven_by,
            venue=venue, process_started_at=process_started_at,
            clear_targeting_metadata=clear_targeting_metadata, local_machine=local_machine,
            expected_head_session_id=expected_head_session_id, head_lookup=head_lookup,
            producer_folds=producer_folds, preparing_fold=preparing_fold,
        )
        if status == "live":
            row = self.get_live_session(session_id)
            note_served(self, now, session_id, row["session_id"] if row else "")
        return status

    def create_cli_mode_reservation(
        self, worktree_id: str, *, now: float, ttl_seconds: float = 300.0,
        venue: str | None = None,
    ) -> str | None:
        """Atomically reserve a worktree's next CLI-mode Session Host.

        Returns the new ``reservation_id``, or ``None`` if refused because a
        not-yet-expired reservation already holds this worktree (one active
        CLI-mode allocation per worktree at a time --
        §one-host-per-cwd-lane). An expired reservation (past ``expires_at``)
        is silently replaced, whether or not it was ever claimed -- an expired
        reservation is not a live session.

        ``venue`` is the optional opaque JSON venue descriptor the claiming
        registration inherits into ``live_sessions.venue``.

        This is the explicit, operator-initiated half of
        §opt-in-not-ambient-default: nothing calls this on a caller's behalf,
        so no worktree is CLI-mode-eligible unless someone deliberately
        allocated one.
        """
        reservation_id = uuid.uuid4().hex
        cur = self.execute_write(
            "INSERT INTO cli_mode_reservations "
            "(worktree_id, reservation_id, created_at, expires_at, "
            "claimed_by_session_id, venue) "
            "VALUES (?, ?, ?, ?, NULL, ?) "
            "ON CONFLICT(worktree_id) DO UPDATE SET "
            "reservation_id=excluded.reservation_id, "
            "created_at=excluded.created_at, expires_at=excluded.expires_at, "
            "claimed_by_session_id=NULL, venue=excluded.venue "
            "WHERE cli_mode_reservations.expires_at <= excluded.created_at",
            (worktree_id, reservation_id, now, now + ttl_seconds, venue),
        )
        return reservation_id if cur.rowcount == 1 else None

    def get_cli_mode_reservation(self, worktree_id: str) -> dict[str, Any] | None:
        rows = self.execute_read(
            "SELECT * FROM cli_mode_reservations WHERE worktree_id=?",
            (worktree_id,),
        )
        return dict(rows[0]) if rows else None

    def claim_cli_mode_reservation(
        self, worktree_id: str, session_id: str, *, now: float,
    ) -> bool:
        """Atomically claim the worktree's pending CLI-mode reservation, if any.

        Returns ``True`` only when an unclaimed, unexpired reservation existed
        and this call claimed it. A second claim attempt (e.g. a heartbeat
        re-registration) safely no-ops (``False``) once claimed -- callers
        should treat that as "already claimed", not an error.
        """
        cur = self.execute_write(
            "UPDATE cli_mode_reservations SET claimed_by_session_id=? "
            "WHERE worktree_id=? AND claimed_by_session_id IS NULL "
            "AND expires_at > ?",
            (session_id, worktree_id, now),
        )
        return cur.rowcount == 1

    def release_cli_mode_reservation(
        self,
        worktree_id: str,
        *,
        reservation_id: str | None = None,
        unclaimed_only: bool = False,
    ) -> int:
        """Delete a CLI-mode reservation -- by worktree, or the exact
        ``reservation_id`` if given (refuses to delete a different, newer
        reservation created since). With ``unclaimed_only``, also refuses to
        delete a reservation a session has already claimed. Returns how many
        rows were removed."""
        claim_predicate = " AND claimed_by_session_id IS NULL" if unclaimed_only else ""
        if reservation_id is not None:
            cur = self.execute_write(
                "DELETE FROM cli_mode_reservations "
                f"WHERE worktree_id=? AND reservation_id=?{claim_predicate}",
                (worktree_id, reservation_id),
            )
        else:
            cur = self.execute_write(
                f"DELETE FROM cli_mode_reservations WHERE worktree_id=?{claim_predicate}",
                (worktree_id,),
            )
        return cur.rowcount

    def update_live_turn_state(
        self,
        session_id: str,
        *,
        turn_state: str | None,
        last_activity_at: float,
        last_turn_completed_at: float | None = None,
    ) -> None:
        """Update a live session's derived turn-state + last-activity timestamp.

        Called from the represented event-ingest path (Phase 7 Channel A). A
        no-op for a session_id that isn't registered. Also refreshes
        ``updated_at`` so activity keeps the registration fresh. When
        ``last_turn_completed_at`` is provided, records turn completion time
        separately from inbound-message ``last_activity_at``.
        """
        if last_turn_completed_at is not None:
            self.execute_write(
                "UPDATE live_sessions SET turn_state=?, last_activity_at=?, "
                "last_turn_completed_at=?, updated_at=? "
                f"WHERE session_id={_CANON} AND status != 'taken-over'",
                (
                    turn_state,
                    last_activity_at,
                    last_turn_completed_at,
                    last_activity_at,
                    session_id,
                    session_id,
                ),
            )
            return
        self.execute_write(  # alias-aware like ack_live_messages (rollover between them)
            "UPDATE live_sessions SET turn_state=?, last_activity_at=?, "
            f"updated_at=? WHERE session_id={_CANON} AND status != 'taken-over'",
            (turn_state, last_activity_at, last_activity_at, session_id, session_id),
        )

    def init_live_turn_state_if_unset(
        self,
        session_id: str,
        *,
        turn_state: str,
        last_activity_at: float | None = None,
        last_turn_completed_at: float | None = None,
    ) -> int:
        """Initialize ``turn_state`` (and optional timestamps) from replay only
        when the session has not yet observed any turn state."""
        cur = self.execute_write(
            "UPDATE live_sessions SET turn_state=?, "
            "last_activity_at=COALESCE(last_activity_at, ?), "
            "last_turn_completed_at=COALESCE(last_turn_completed_at, ?) "
            f"WHERE session_id={_CANON} AND turn_state IS NULL",
            (
                turn_state,
                last_activity_at,
                last_turn_completed_at,
                session_id,
                session_id,
            ),
        )
        return cur.rowcount

    def merge_last_turn_completed_at(
        self,
        session_id: str,
        *,
        last_turn_completed_at: float,
    ) -> int:
        """Monotonically advance ``last_turn_completed_at`` from replay without
        lowering a newer live timestamp or changing ``turn_state``."""
        cur = self.execute_write(
            "UPDATE live_sessions SET last_turn_completed_at=? "
            f"WHERE session_id={_CANON} "
            "AND (last_turn_completed_at IS NULL OR last_turn_completed_at < ?)",
            (last_turn_completed_at, session_id, session_id, last_turn_completed_at),
        )
        return cur.rowcount

    def update_live_progress(
        self, session_id: str, *, latest_progress: str, now: float
    ) -> bool:
        """Store an operator-driven session's latest progress beat (JSON).

        Latest-only (overwrite); also refreshes ``updated_at``. Returns True if a
        registered session was updated, False if ``session_id`` is unknown
        (Phase 7 Slice 7c). The live-session analogue of a dispatched task's
        ``latest_progress``.
        """
        cur = self.execute_write(
            "UPDATE live_sessions SET latest_progress=?, updated_at=? "
            f"WHERE session_id={_CANON} AND status != 'taken-over'",  # alias-aware: a beat to a retired id still lands
            (latest_progress, now, session_id, session_id),
        )
        return cur.rowcount > 0

    def deregister_live_session(
        self, session_id: str, *, pid: int | None = None, process_started_at: float | None = None,
    ) -> bool:
        """Atomically remove a live registration, its queue and aliases; True only if this exact row went.

        With the deregistering process's identity, only a row that process
        registered goes: another process's (a replacement that registered the
        id between this process's cleanup DELETEs) is left alone, checked in
        the same statement. Omitted on either side, a field never conflicts."""
        conn = self._get_conn()
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                match_params = (
                    session_id, pid, pid, process_started_at, process_started_at,
                    PROCESS_START_TOLERANCE_SECONDS,
                )
                row = conn.execute(
                    "SELECT session_id, worktree_id, cwd, canonical_cwd, machine, venue, registered_at, updated_at, status "
                    "FROM live_sessions WHERE session_id=? AND status != 'taken-over' "
                    "AND (? IS NULL OR pid IS NULL OR pid = ?) "
                    "AND (? IS NULL OR process_started_at IS NULL "
                    "     OR ABS(process_started_at - ?) < ?)",
                    match_params,
                ).fetchone()
                if row is None:
                    conn.rollback()
                    return False
                from .db_live_session_aliases import preserve_cli_assignment_row_in_tx

                # Normal CLI shutdown deregisters the process without concluding the
                # Worktrees conversation; retain assignment evidence until conclusion/takeover.
                preserve_cli_assignment_row_in_tx(conn, row)
                if conn.execute(
                    "DELETE FROM live_sessions WHERE session_id=? "
                    "AND (? IS NULL OR pid IS NULL OR pid = ?) "
                    "AND (? IS NULL OR process_started_at IS NULL "
                    "     OR ABS(process_started_at - ?) < ?)",
                    match_params,
                ).rowcount != 1:
                    conn.rollback()
                    return False
                conn.execute(
                    "DELETE FROM live_messages WHERE session_id=? AND disposition_json IS NULL "
                    "AND runtime_custody_json IS NULL AND handoff_json IS NULL "
                    "AND producer_target_json IS NULL "
                    "AND kind!='control:answer-question'", (session_id,),
                )
                conn.execute("DELETE FROM live_session_aliases WHERE alias_session_id=? "
                             "OR target_session_id=?", (session_id, session_id))
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                raise

    def expire_live_sessions_for_worktree(
        self, worktree_id: str, *, now: float, expected_session_id: str | None = None
    ) -> int:
        """Immediately demote every ``live`` registration for a worktree to the
        **terminal ``taken-over``** state and drop its undelivered inbox
        messages -- the *invalidate-on-take-over* hook (#2906 + #2912).

        A take-over has just terminated the interactive CLI, so a lingering
        ``status=='live'`` row must not keep the worktree un-ownable (it would
        trip the resume guard against the reclaim) nor accept a message that
        raced control changing hands. Unlike the reaper's lease-lapse
        ``expired`` (which a returning CLI's re-register upsert legitimately
        revives), ``taken-over`` is **terminal**: :meth:`register_live_session`
        refuses to revive it, so a killed predecessor's in-flight heartbeat can
        never flip its own row back to ``live`` after take-over (#2912). Returns
        how many registrations were demoted. Idempotent: a worktree with no live
        row is a no-op.

        ``expected_session_id``, when given, fences this demotion to *only*
        that exact ``session_id`` -- a caller that stopped one specific
        interactive CLI and knows its session id (the refusal's holder) should
        pass it, so a genuinely different CLI that registered for this
        worktree in the gap between the stop returning and this call (a fresh,
        never-confirmed-dead claimant) is left untouched rather than
        collaterally demoted (#2906 race hardening).
        """
        if expected_session_id is not None:  # alias-aware: the holder may have been renamed
            cur = self.execute_write(
                "UPDATE live_sessions SET status='taken-over', updated_at=? "
                f"WHERE worktree_id=? AND status='live' AND session_id={_CANON}",
                (now, worktree_id, expected_session_id, expected_session_id),
                membership=True,
            )
        else:
            cur = self.execute_write(
                "UPDATE live_sessions SET status='taken-over', updated_at=? "
                "WHERE worktree_id=? AND status='live'",
                (now, worktree_id),
                membership=True,
            )
        n = cur.rowcount
        if n:
            self.execute_write(
                "DELETE FROM live_messages WHERE delivered_at IS NULL AND consumed_at IS NULL AND disposition_json IS NULL "
                "AND runtime_custody_json IS NULL AND handoff_json IS NULL "
                "AND producer_target_json IS NULL AND kind!='control:answer-question' "
                "AND session_id IN ("
                "SELECT session_id FROM live_sessions "
                "WHERE worktree_id=? AND status='taken-over')",
                (worktree_id,),
            )
        from .db_live_session_aliases import clear_cli_placement_assignments_for_worktree

        clear_cli_placement_assignments_for_worktree(
            self, worktree_id, expected_session_id=expected_session_id,
        )
        return n

    def reap_stale_live_sessions(
        self,
        *,
        now: float,
        stale_seconds: float = LIVE_SESSION_STALE_SECONDS,
        purge_seconds: float = LIVE_SESSION_PURGE_SECONDS,
        pid_alive: Callable[[Any], bool | None] = local_pid_alive,
    ) -> int:
        """Reconcile lapsed live-session leases against real process liveness,
        then purge long-dead rows (#2880, #3144, #3145).

        Three idempotent phases, run every sweep:

        1. **PID reconcile.** A lapsed heartbeat lease does *not* prove the CLI
           exited: the process can be alive while its extension stopped
           heartbeating (a wedged session / stalled event loop). For every row
           whose lease has lapsed (or that is already ``wedged``) we probe its
           pid:

           - **provably gone** -> ``expired`` (a dead CLI must never keep a
             worktree un-ownable, #2880), and its undelivered inbox messages are
             dropped so they can't reach a wrong future incarnation (#2906);
           - **still alive** -> ``wedged`` -- a distinct state that keeps the
             session legible and reclaimable to consumers (Neuron Forge can
             offer a read + explicit reclaim instead of pretending it is gone
             and forcing a blind take-over, #3145) while still reading as *not
             fresh* for the ownership/steer guards (``live_session_is_fresh``
             excludes it);
           - **undeterminable** (Windows / bad pid) -> lease fallback: demote a
             lapsed ``live`` row to ``expired`` exactly as before (#2880); leave
             an existing ``wedged`` row alone (can't confirm its death).

           A returning CLI's re-register upsert flips ``expired``/``wedged`` back
           to ``live``.

        2. **Purge.** ``expired`` and terminal ``taken-over`` rows whose
           ``updated_at`` is older than the purge grace window are DELETEd (with
           any leftover inbox messages), so the registry self-cleans instead of
           accumulating a graveyard that ``list`` and consumers surface (#3144).
           ``wedged`` rows are never purged -- their process is alive.

        Returns the number of registrations demoted *out of* ``live`` this sweep
        (expired + wedged). Idempotent: a re-run with nothing lapsed does no
        work.
        """
        cutoff = now - stale_seconds
        # Phase 1 -- scan lapsed-live rows AND existing wedged rows (a wedged
        # row whose process later exits must still progress to expired/purge).
        scan = self.execute_read(
            "SELECT session_id, pid, status, venue FROM live_sessions "
            "WHERE (status='live' AND updated_at < ?) OR status='wedged'",
            (cutoff,),
        )
        expire_from_live: list[str] = []
        wedge_from_live: list[str] = []
        expire_from_wedged: list[str] = []
        for row in scan:
            # A venue-hosted session's pid belongs to the remote machine;
            # probing it on this host is meaningless (it could even match an
            # unrelated local process), so treat it as undeterminable and use
            # the lease fallback.
            alive = None if row["venue"] else pid_alive(row["pid"])
            if row["status"] == "live":
                if alive is True:
                    wedge_from_live.append(row["session_id"])
                else:  # gone or undeterminable -> lease fallback
                    expire_from_live.append(row["session_id"])
            else:  # already wedged
                if alive is False:
                    expire_from_wedged.append(row["session_id"])

        demoted = 0

        def _in(ids: list[str]) -> str:
            return ",".join("?" * len(ids))

        # live -> expired (re-check the lease in the WHERE so a row revived by a
        # heartbeat between the SELECT and this UPDATE is not wrongly demoted).
        if expire_from_live:
            cur = self.execute_write(
                f"UPDATE live_sessions SET status='expired' "
                f"WHERE session_id IN ({_in(expire_from_live)}) "
                f"AND status='live' AND updated_at < ?",
                (*expire_from_live, cutoff),
                membership=True,
            )
            demoted += cur.rowcount
            self.execute_write(
                f"DELETE FROM live_messages WHERE delivered_at IS NULL AND consumed_at IS NULL AND disposition_json IS NULL "
                "AND runtime_custody_json IS NULL AND handoff_json IS NULL "
                "AND producer_target_json IS NULL AND kind!='control:answer-question' "
                f"AND session_id IN ({_in(expire_from_live)})",
                tuple(expire_from_live),
            )
        # live -> wedged (same lease re-check guard).
        if wedge_from_live:
            cur = self.execute_write(
                f"UPDATE live_sessions SET status='wedged' "
                f"WHERE session_id IN ({_in(wedge_from_live)}) "
                f"AND status='live' AND updated_at < ?",
                (*wedge_from_live, cutoff),
                membership=True,
            )
            demoted += cur.rowcount
        # wedged -> expired (process confirmed gone). Guarded on status='wedged'
        # so a row revived to 'live' since the scan is left untouched.
        if expire_from_wedged:
            self.execute_write(
                f"UPDATE live_sessions SET status='expired', updated_at=? "
                f"WHERE session_id IN ({_in(expire_from_wedged)}) "
                f"AND status='wedged'",
                (now, *expire_from_wedged),
                membership=True,
            )
            self.execute_write(
                f"DELETE FROM live_messages WHERE delivered_at IS NULL AND consumed_at IS NULL AND disposition_json IS NULL "
                "AND runtime_custody_json IS NULL AND handoff_json IS NULL "
                "AND producer_target_json IS NULL AND kind!='control:answer-question' "
                f"AND session_id IN ({_in(expire_from_wedged)})",
                tuple(expire_from_wedged),
            )

        # Phase 2 -- purge long-dead rows (expired / taken-over) past the grace
        # window, so the registry does not accumulate a graveyard (#3144).
        purge_cutoff = now - purge_seconds
        dead = self.execute_read(
            "SELECT session_id FROM live_sessions "
            "WHERE status IN ('expired', 'taken-over') AND updated_at < ?",
            (purge_cutoff,),
        )
        if dead:
            dead_ids = [r["session_id"] for r in dead]
            from .db_live_session_aliases import preserve_expired_cli_assignments_before_purge

            preserve_expired_cli_assignments_before_purge(self, dead_ids)
            self.execute_write(
                f"DELETE FROM live_messages WHERE session_id IN ({_in(dead_ids)}) AND disposition_json IS NULL "
                "AND runtime_custody_json IS NULL AND handoff_json IS NULL "
                "AND producer_target_json IS NULL AND kind!='control:answer-question'",
                tuple(dead_ids),
            )
            self.execute_write(  # its aliases go with it (live_sessions_drop_orphaned_aliases),
                # in the same statement: a separate cleanup could delete an alias
                # a registration re-created for a purged id in between.
                f"DELETE FROM live_sessions WHERE session_id IN ({_in(dead_ids)})",
                tuple(dead_ids),
                membership=True,
            )
        return demoted

    def active_live_session_and_alias_ids(self) -> set[str]:
        """Return every session ID currently retained in ``live_sessions`` or its alias table."""
        rows = self.execute_read(
            "SELECT session_id AS sid FROM live_sessions "
            "UNION SELECT alias_session_id AS sid FROM live_session_aliases "
            "UNION SELECT target_session_id AS sid FROM live_session_aliases"
        )
        return {str(row["sid"]) for row in rows if row["sid"]}

    def reserve_worktree_ownership(
        self,
        worktree_id: str,
        session_id: str,
        *,
        now: float,
        reclaim: bool = False,
        stale_seconds: float = LIVE_SESSION_STALE_SECONDS,
    ) -> bool:
        """Atomically claim the per-worktree ACP-ownership reservation (#2912).

        The resume verb takes this **before** spawning ACP so that an owned
        session and a live-CLI registration cannot both win a worktree even
        across processes. The claim + the not-held check are a **single**
        ``INSERT ... SELECT ... WHERE NOT EXISTS ... ON CONFLICT DO UPDATE``
        statement, so no register / reserve from another writer can slip between
        the check and the write (the register-after-check window the #2879 guard
        only narrows).

        A non-``reclaim`` claim succeeds only when **no fresh live CLI** holds
        the worktree **and** any existing reservation is either ours or owned by
        a session that is no longer active (running/idle) -- so a stale
        reservation from a crashed/ended owner is reclaimable unless exact end
        is still retiring it. ``reclaim=True`` only overrides ordinary claims.

        Returns True if the reservation is now held by ``session_id``, False if
        another party holds it (a fresh live CLI, or another active owner).
        """
        from .db_end_retirement import retirement_held_sql

        held = retirement_held_sql()
        if reclaim:
            cur = self.execute_write(
                "INSERT INTO worktree_ownership "
                "(worktree_id, session_id, reserved_at, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(worktree_id) DO UPDATE SET "
                "session_id=excluded.session_id, updated_at=excluded.updated_at "
                "WHERE worktree_ownership.session_id=excluded.session_id OR NOT EXISTS ("
                "SELECT 1 FROM sessions s WHERE s.id=worktree_ownership.session_id "
                f"AND {held})",
                (worktree_id, session_id, now, now),
            )
            return cur.rowcount == 1
        cutoff = now - stale_seconds
        cur = self.execute_write(
            "INSERT INTO worktree_ownership "
            "(worktree_id, session_id, reserved_at, updated_at) "
            "SELECT ?, ?, ?, ? "
            "WHERE NOT EXISTS ("
            "  SELECT 1 FROM live_sessions "
            "  WHERE worktree_id = ? AND status = 'live' AND updated_at >= ?"
            ") "
            "ON CONFLICT(worktree_id) DO UPDATE SET "
            "session_id=excluded.session_id, updated_at=excluded.updated_at "
            "WHERE ("
            "    worktree_ownership.session_id = excluded.session_id "
            "    OR NOT EXISTS ("
            "      SELECT 1 FROM sessions s "
            "      WHERE s.id = worktree_ownership.session_id "
            f"        AND (s.status IN ('running', 'idle') OR {held})"
            "    )"
            "  ) AND NOT EXISTS ("
            "    SELECT 1 FROM live_sessions "
            "    WHERE worktree_id = ? AND status = 'live' AND updated_at >= ?"
            "  )",
            (worktree_id, session_id, now, now,
             worktree_id, cutoff, worktree_id, cutoff),
        )
        if cur.rowcount == 1:
            return True
        # 0 rows: either blocked, or the row already names us (a no-op UPDATE
        # whose WHERE held but changed nothing). Confirm current holder.
        row = self.get_worktree_ownership(worktree_id)
        return row is not None and row.get("session_id") == session_id

    def release_worktree_ownership(
        self, *, worktree_id: str | None = None, session_id: str | None = None
    ) -> int:
        """Release an ACP-ownership reservation -- by worktree, by owning
        session, or both (#2912). Transfers to an active handoff replacement
        if one is still starting for ``session_id``.
        Returns how many reservations were removed."""
        if worktree_id is None and session_id is None:
            return 0
        from .placement_resume import release_or_transfer_worktree_ownership_in_tx

        with self._runtime_transaction(write=True) as conn:
            return release_or_transfer_worktree_ownership_in_tx(
                conn, worktree_id=worktree_id, session_id=session_id,
            )

    def get_worktree_ownership(self, worktree_id: str) -> dict[str, Any] | None:
        rows = self.execute_read(
            "SELECT * FROM worktree_ownership WHERE worktree_id=?", (worktree_id,)
        )
        return dict(rows[0]) if rows else None

    def get_live_session_exact(self, session_id: str) -> dict[str, Any] | None:
        rows = self.execute_read(
            "SELECT * FROM live_sessions WHERE session_id=?", (session_id,)
        )
        return dict(rows[0]) if rows else None

    def resolve_live_session_id(self, session_id: str) -> str:
        """Resolve a retired live-session id to its current id, if aliased."""
        current = session_id
        seen: set[str] = set()
        for _ in range(8):
            if current in seen:
                return current
            seen.add(current)
            rows = self.execute_read(
                "SELECT target_session_id FROM live_session_aliases "
                "WHERE alias_session_id=?",
                (current,),
            )
            if not rows:
                return current
            target = rows[0]["target_session_id"]
            if not isinstance(target, str) or not target or target == current:
                return current
            current = target
        return current

    def live_session_aliases_to(self, session_id: str) -> list[str]:
        """Retired ids that now forward to ``session_id``."""
        rows = self.execute_read(
            "SELECT alias_session_id FROM live_session_aliases "
            "WHERE target_session_id=?",
            (session_id,),
        )
        return [r["alias_session_id"] for r in rows]

    def get_live_session(self, session_id: str) -> dict[str, Any] | None:
        sql = f"SELECT * FROM live_sessions WHERE session_id={_CANON}"  # alias + row: one read
        return next((dict(r) for r in self.execute_read(sql, (session_id,) * 2)), None)

    def get_fresh_live_session(
        self,
        session_id: str,
        *,
        now: float,
        stale_seconds: float = LIVE_SESSION_STALE_SECONDS,
    ) -> dict[str, Any] | None:
        """Like :meth:`get_live_session`, but only when the heartbeat lease is
        still valid (see :func:`live_session_is_fresh`); else None."""
        row = self.get_live_session(session_id)
        if row is None or not live_session_is_fresh(row, now, stale_seconds):
            return None
        return row

    def list_live_sessions(
        self, worktree_id: str | None = None, *, include_dead: bool = False
    ) -> list[dict[str, Any]]:
        """List live-session registrations, optionally scoped to a worktree.

        By default this **hides dead rows** -- terminal ``expired`` and
        ``taken-over`` registrations -- so ``list`` and consumers (Neuron Forge)
        see only sessions that still matter: ``live`` (fresh) and ``wedged``
        (process alive but heartbeat-stalled, #3145). Dead rows self-clean via
        the reaper's purge (#3144); pass ``include_dead=True`` to see them for
        debugging.
        """
        dead_clause = (
            "" if include_dead else "status NOT IN ('expired', 'taken-over')"
        )
        clauses = []
        params: list[Any] = []
        if worktree_id:
            clauses.append("worktree_id=?")
            params.append(worktree_id)
        if dead_clause:
            clauses.append(dead_clause)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.execute_read(
            f"SELECT * FROM live_sessions{where} ORDER BY updated_at DESC",
            tuple(params),
        )
        return [dict(r) for r in rows]

    def list_fresh_live_sessions(
        self,
        worktree_id: str | None = None,
        *,
        now: float,
        stale_seconds: float = LIVE_SESSION_STALE_SECONDS,
    ) -> list[dict[str, Any]]:
        """Live registrations with a still-valid heartbeat lease (fresh only).

        The load-bearing query for the atomic ownership guard (#2879): a worktree
        is held by a live CLI only if it has a *fresh* ``live`` registration, so
        a stale/expired corpse never blocks an owned resume."""
        return [
            r
            for r in self.list_live_sessions(worktree_id)
            if live_session_is_fresh(r, now, stale_seconds)
        ]

    def resolve_live_session(
        self,
        handle: str,
        *,
        now: float,
        stale_seconds: float = LIVE_SESSION_STALE_SECONDS,
        qualified_peer: bool = False,
    ) -> dict[str, Any] | None:
        """Resolve a *handle* -> its current live session row (or None).

        A handle is an exact ``session_id``, a qualified
        ``live:machine:project:worktree`` address, or a **worktree handle**
        (``worktree_id``). This is the load-bearing addressing primitive for
        D3: an agent is a *series of sessions in one worktree*, so peers address
        it by worktree handle and the bridge resolves that to whichever session
        is live *right now* -- so identity and ``reply-to`` survive a handoff.

        Precedence:
          1. exact ``session_id`` match (returned regardless of freshness, to
             preserve direct-id delivery; a durable message queue waits for the
             session either way);
          2. else the **current fresh live incarnation** whose ``worktree_id``
             equals the handle, using the same immutable-registration ordering
             as the atomic enqueue fence. A later heartbeat on an older
             incarnation cannot make it current again.

        Returns None when the handle is neither a known session id nor a
        currently-live worktree.
        """
        from .live_peer_address import LivePeerAddress, resolve_qualified_peer

        exact = None if qualified_peer else self.get_live_session(handle)
        if exact is not None:
            return exact
        address = LivePeerAddress.parse(handle)
        if address is not None:
            return resolve_qualified_peer(cast("Database", self), address, now=now, stale_seconds=stale_seconds)
        if qualified_peer:
            raise ValueError("peer address must be live:<machine>:<project>:<worktree>")
        cutoff = now - stale_seconds
        rows = self.execute_read(
            "SELECT * FROM live_sessions "
            "WHERE worktree_id=? AND status='live' AND updated_at>=? "
            "ORDER BY registered_at DESC, updated_at DESC LIMIT 1",
            (handle, cutoff),
        )
        return dict(rows[0]) if rows else None

    def current_live_session_for_worktree(
        self,
        worktree_id: str,
        *,
        now: float,
        stale_seconds: float = LIVE_SESSION_STALE_SECONDS,
        machine: str | None = None,
        project: str | None = None,
    ) -> str | None:
        """Current fresh live incarnation, optionally scoped by machine/project."""
        from .live_peer_address import current_worktree_session
        return current_worktree_session(
            cast("Database", self), worktree_id, now=now, stale_seconds=stale_seconds,
            machine=machine, project=project,
        )

    def current_represented_session_for_worktree(
        self,
        worktree_id: str,
        *,
        now: float,
        stale_seconds: float = LIVE_SESSION_STALE_SECONDS,
    ) -> str | None:
        """Return the current readable live or wedged represented incarnation.

        Messaging intentionally excludes ``wedged`` rows; result inspection must
        retain them because the process is still known alive and its represented
        tail remains useful.
        """
        from .live_peer_address import current_worktree_session
        return current_worktree_session(
            cast("Database", self), worktree_id, now=now, stale_seconds=stale_seconds, include_wedged=True,
        )

    def enqueue_live_message(
        self, session_id: str, sender: str, body: str, now: float,
        reply_to: str | None = None, kind: str = "prompt",
        delivery: str = "queue",
        idempotency_key: str | None = None,
        *,
        runtime_admission: RuntimeAdmission | None = None,
        message_version: int | None = None,
        message_requires: tuple[str, ...] = (),
    ) -> int:
        """Enqueue a message for delivery into a live session; return its id.

        ``kind`` is the D2 intent tag: ``prompt`` (a work directive, the
        default) vs ``notify``/``status-check`` (a terse out-of-band ack, never
        new work). Rendered into the delivered envelope so the receiver reacts
        appropriately.
        """
        delivery = _validate_live_message_delivery(delivery)
        association = _live_message_association(kind, runtime_admission)
        from .message_contracts import producer_contract

        contract = producer_contract(kind, type_version=message_version, requires=message_requires)
        cur = self._execute_runtime_admitted_write(
            "INSERT INTO live_messages (session_id, sender, body, reply_to, "
            "kind, delivery, idempotency_key, created_at, consumption_tracked, runtime_custody_json, message_contract_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
            (session_id, sender, body, reply_to, kind, delivery, idempotency_key, now,
             association, contract),
            runtime_admission,
        )
        self.live_inbox_wakeup.notify(session_id)
        return int(cur.lastrowid or 0)

    def enqueue_live_message_if_fresh(
        self,
        session_id: str,
        *,
        sender: str,
        body: str,
        now: float,
        reply_to: str | None = None,
        kind: str = "prompt",
        delivery: str = "queue",
        expected_session_id: str | None = None,
        idempotency_key: str | None = None,
        stale_seconds: float = LIVE_SESSION_STALE_SECONDS,
        report_duplicate: bool = False,
        require_idle: bool = False,
        runtime_admission: RuntimeAdmission | None = None,
        enrolled_inbox: bool = False,
        inbox_refusal: str | None = None,
        exact_session: bool = False,
        message_version: int | None = None,
        message_requires: tuple[str, ...] = (),
    ) -> tuple[int | None, str | None]:
        """Atomically persist input or return its original keyed receipt.

        ``enrolled_inbox`` ordinary input requires a known target and matching
        target assertions, not a current frontend, heartbeat or receiver.
        Receiver selection and effect admission remain consumer operations.

        Controls and unenrolled legacy admission retain the atomic freshness,
        worktree-supersession and runtime-association checks. An identical
        keyed retry recovers its original input before those delivery checks;
        ``report_duplicate`` distinguishes that recovery from a new insert.
        """
        from .live_message_enqueue import LiveMessageEnqueue, enqueue_fresh

        delivery = _validate_live_message_delivery(delivery)
        if not enrolled_inbox:
            _live_message_association(kind, runtime_admission)
        result = enqueue_fresh(cast("Database", self), LiveMessageEnqueue(
            session_id, sender, body, now, reply_to, kind, delivery,
            expected_session_id, idempotency_key, stale_seconds, report_duplicate, require_idle,
            exact_session, message_version, message_requires,
        ), runtime_admission, enrolled_inbox=enrolled_inbox, inbox_refusal=inbox_refusal)
        if result[0] is not None and result[1] is None:
            self.live_inbox_wakeup.notify(session_id)
            if expected_session_id and expected_session_id != session_id:
                self.live_inbox_wakeup.notify(expected_session_id)
            row = self.get_live_session(session_id)
            if row is not None and row["session_id"] != session_id:
                self.live_inbox_wakeup.notify(row["session_id"])
        return result

    def list_pending_live_messages(
        self, session_id: str, *, exact_native: bool = True, plugin_readiness: bool = True,
    ) -> list[dict[str, Any]]:
        """Unacknowledged, unconsumed messages, oldest-first (delivery order).

        Session controls (``kind`` starting with ``control:``, e.g. a mode
        change) are excluded: they are claimed apart (:meth:`claim_live_controls`),
        so an extension that predates controls never delivers one as a prompt.
        Consumption prevents replay even when the separate SDK ACK is lost.
        """
        from .legacy_inbox import pending

        return pending(
            cast("Database", self), session_id,
            exact_native=exact_native, plugin_readiness=plugin_readiness,
        )

    def ack_live_messages(
        self,
        session_id: str,
        ids: list[int],
        now: float,
        *,
        controls: bool = False,
        outcome: str | None = None,
        questions_only: bool = False,
    ) -> int:
        """Mark the given messages delivered; return how many rows changed.

        Scoped to ``session_id`` so a caller can only ack its own queue, and
        idempotent (already-delivered rows are left untouched by the
        ``delivered_at IS NULL`` guard), so a redelivered ack never errors.
        Messages and controls are acked apart (``controls``), so a message ack
        can't settle a control nor a control ack a message. A control is
        settled only after its extension claimed it, recording ``outcome``
        (``applied`` or ``rejected``).
        """
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        if controls:
            from .live_questions import QUESTION_CONTROL

            question_filter = "kind=?" if questions_only else "kind!=?"
            cur = self.execute_write(
                f"UPDATE live_messages SET delivered_at=?, outcome=? "
                f"WHERE session_id={MESSAGE_TARGET_SQL} AND delivered_at IS NULL AND kind LIKE 'control:%' "
                "AND disposition_json IS NULL "
                "AND runtime_custody_json IS NULL AND handoff_json IS NULL "
                f"AND {question_filter} AND claimed_at IS NOT NULL AND id IN ({placeholders})",
                (now, outcome or "applied", session_id, session_id, session_id, QUESTION_CONTROL, *ids),
            )
        else:
            from .durable_inbox import LEGACY_SUPPORTED_SQL

            cur = self.execute_write(
                "UPDATE live_messages SET delivered_at=?, "
                "claimed_at=CASE WHEN producer_target_json IS NOT NULL "
                "THEN COALESCE(claimed_at,?) ELSE claimed_at END "
                f"WHERE session_id={MESSAGE_TARGET_SQL} AND delivered_at IS NULL AND kind NOT LIKE 'control:%' "
                "AND handoff_json IS NULL AND runtime_custody_json IS NULL "
                "AND disposition_json IS NULL "
                "AND (producer_target_json IS NULL OR claimed_at IS NOT NULL OR NOT EXISTS ("
                "SELECT 1 FROM bridge_inbox_consumers WHERE session_id=live_messages.session_id)) "
                f"AND {LEGACY_SUPPORTED_SQL} "
                f"AND id IN ({placeholders})",
                (now, now, session_id, session_id, session_id, *ids),
            )
        return cur.rowcount
