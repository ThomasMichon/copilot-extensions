"""Database session lifecycle helpers."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
import sqlite3
import time
from typing import TYPE_CHECKING, Any, cast
import uuid

from .runtime_custody import RuntimeAdmission, admission_document
from .creation_writer_schema import METADATA_RECOVERY_HELD, RETAINED_RECOVERY_HELD

if TYPE_CHECKING:
    from .db import Database
    from .db_end_retirement import EndRecoveryWriteGuard
    from .session_host.host_index import HostRecord


class _SessionsMixin:
    """Bridge-owned session lifecycle helpers."""

    def retained_recovery_held(self, session_id: str) -> bool:
        self = cast("Database", self)
        return bool(self.execute_read(
            "SELECT 1 FROM sessions WHERE id=? AND "
            f"({self._retained_recovery_held_predicate()})", (session_id,),
        ))

    def has_retained_custody(self, session_id: str) -> bool:
        self = cast("Database", self)
        recovery_held = self._retained_recovery_held_predicate()
        return bool(self.execute_read(
            "SELECT 1 FROM sessions WHERE id=? AND "
            f"(runtime_custody_json IS NOT NULL OR ({recovery_held})) "
            "UNION ALL SELECT 1 FROM turns WHERE session_id=? "
            "AND runtime_custody_json IS NOT NULL",
            (session_id, session_id),
        ))

    def _retained_recovery_held_predicate(self, conn: sqlite3.Connection | None = None) -> str:
        self = cast("Database", self)
        conn = self._get_conn() if conn is None else conn
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='acquisition_launch_gates'"
        ).fetchone() is None:
            return f"({METADATA_RECOVERY_HELD}) OR ({RETAINED_RECOVERY_HELD})"
        return (
            "sessions.id IN (SELECT session_id FROM acquisition_launch_gates "
            "WHERE driver='retained-recovery' AND session_id IS NOT NULL) OR "
            f"({METADATA_RECOVERY_HELD}) OR ({RETAINED_RECOVERY_HELD})"
        )

    def create_session(
        self,
        session_id: str,
        name: str,
        agent_name: str | None,
        target_dir: str | None,
        target_type: str,
        status: str,
        now: float,
        config_json: str | None = None,
        target_json: str | None = None,
        caller_id: str | None = None,
        caller_session_id: str | None = None,
        acp_session_id: str | None = None,
        background_recovery_enabled: bool = True,
        runtime_admission: RuntimeAdmission | None = None,
        _on_create: Callable[[sqlite3.Connection], None] | None = None,
        placement_worktree_id: str | None = None,
        placement_explicit_dir: str | None = None,
        placement_anchor_dir: str | None = None,
        allow_additional_anchor: bool = False,
        exclude_session_ids: tuple[str, ...] = (),
        local_machine: str | None = None,
        _defer_durable_cli_check: bool = False,
        _verified_durable: set[tuple[str, str, int]] | None = None,
    ) -> None:
        self = cast("Database", self)
        statement = (
            "INSERT INTO sessions (id, name, agent_name, caller_id, "
            "caller_session_id, target_dir, "
            "target_type, status, config_json, target_json, "
            "background_recovery_enabled, created_at, updated_at, acp_session_id, "
            "runtime_custody_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        parameters = (session_id, name, agent_name, caller_id, caller_session_id,
             target_dir, target_type,
             status, config_json, target_json,
             int(background_recovery_enabled and runtime_admission is None),
             now, now, acp_session_id, admission_document(runtime_admission))
        if _on_create is not None and runtime_admission is not None:
            raise ValueError("Ordinary native import cannot borrow runtime admission")
        if (
            placement_worktree_id is not None
            or placement_explicit_dir is not None
            or placement_anchor_dir is not None
        ):
            import json as _json

            from .placement_admission import (
                assert_placement_free_in_tx,
                canonical_placement_dir,
                dir_ownership_key,
                local_machine_key,
                norm_path,
                prepare_live_session_canonical_cwds,
                prepare_managed_session_canonical_dirs,
                _dir_keys,
            )

            explicit_keys = _dir_keys(placement_explicit_dir) if placement_explicit_dir else frozenset()
            anchor_keys = _dir_keys(placement_anchor_dir) if placement_anchor_dir else frozenset()
            target_keys = explicit_keys | anchor_keys
            canonical_owner_dir = canonical_placement_dir(placement_anchor_dir or placement_explicit_dir)
            local_host = (
                local_machine
                if isinstance(local_machine, str) and local_machine.strip()
                else local_machine_key(fallback_machine=getattr(self, "_local_machine", None))
            )
            foreign_hosts = frozenset(getattr(self, "_foreign_machine_keys", frozenset()))
            live_overrides = prepare_live_session_canonical_cwds(
                self,
                local_machine=local_host,
                foreign_machines=foreign_hosts,
                target_keys=target_keys,
            )
            session_overrides = prepare_managed_session_canonical_dirs(
                self, target_keys=target_keys,
            )
            try:
                cfg_obj = _json.loads(config_json) if config_json else {}
                if not isinstance(cfg_obj, dict):
                    cfg_obj = {}
            except ValueError:
                cfg_obj = {}
            cfg_obj["placement_assigned"] = True
            if placement_anchor_dir:
                cfg_obj["placement_anchor_dir"] = norm_path(placement_anchor_dir)
            if allow_additional_anchor:
                cfg_obj["allow_additional_anchor"] = True
            if canonical_owner_dir:
                cfg_obj["placement_dir"] = canonical_owner_dir
            replaces = [sid for sid in exclude_session_ids if sid]
            if replaces and not allow_additional_anchor:
                cfg_obj["placement_replaces"] = replaces
            config_json = _json.dumps(cfg_obj)
            parameters = (session_id, name, agent_name, caller_id, caller_session_id,
                 target_dir, target_type,
                 status, config_json, target_json,
                 int(background_recovery_enabled and runtime_admission is None),
                 now, now, acp_session_id, admission_document(runtime_admission))

            canonical_dir_owner = (
                dir_ownership_key(canonical_owner_dir)
                if canonical_owner_dir and not allow_additional_anchor
                else None
            )
            verified_durable: set[tuple[str, str, int]] = (
                set(_verified_durable) if _verified_durable is not None else set()
            )
            unverified_durable: dict[str, dict[str, int]] = {}
            head_cache: dict[str, Any] = {}
            exclude_set = {session_id, *exclude_session_ids}
            for _attempt in range(5):
                if unverified_durable:
                    from .placement_locality import verify_stale_cli_heads

                    for wt_k in unverified_durable:
                        head_cache.pop(wt_k, None)
                    stale_sets = {wt_k: set(rev_map.keys()) for wt_k, rev_map in unverified_durable.items()}
                    obs_revs = {
                        (wt_k, s_id): rev
                        for wt_k, rev_map in unverified_durable.items()
                        for s_id, rev in rev_map.items()
                    }
                    verify_stale_cli_heads(
                        stale_sets, head_cache=head_cache, db=self, observed_revisions=obs_revs,
                    )
                    for wt_k, rev_map in unverified_durable.items():
                        for s_id, rev in rev_map.items():
                            verified_durable.add((wt_k, s_id, rev))
                    unverified_durable = {}
                    live_overrides = prepare_live_session_canonical_cwds(
                        self,
                        local_machine=local_host,
                        foreign_machines=foreign_hosts,
                        target_keys=target_keys,
                    )
                retry_needed = False
                with self._runtime_transaction(
                    write=True,
                    full_sync=runtime_admission is not None or _on_create is not None,
                    membership=True,
                ) as conn:
                    if replaces:
                        from .db_end_retirement import retirement_held
                        from .placement_admission import PlacementAdmissionError

                        if any(retirement_held(conn, session_id=sid) for sid in replaces):
                            raise PlacementAdmissionError(
                                "exact_end_retirement", "Finish the exact end before replacing its assignment",
                            )
                    assert_placement_free_in_tx(
                        conn,
                        worktree_id=placement_worktree_id,
                        explicit_dir=placement_explicit_dir,
                        explicit_dir_keys=explicit_keys,
                        anchor_dir=placement_anchor_dir,
                        anchor_dir_keys=anchor_keys,
                        allow_additional_anchor=allow_additional_anchor,
                        is_handoff_replacement=bool(replaces),
                        require_no_anchor_custody=bool(anchor_keys),
                        exclude_session_ids=(session_id, *exclude_session_ids),
                        now=now,
                        retained_recovery_predicate=self._retained_recovery_held_predicate(conn),
                        local_machine=local_host,
                        foreign_machines=foreign_hosts,
                        live_canonical_overrides=live_overrides,
                        session_canonical_overrides=session_overrides,
                    )
                    if not allow_additional_anchor:
                        from .db_live_session_aliases import collect_durable_cli_assignments_in_tx
                        from .placement_locality import DurableCliVerificationRequired

                        durable_map = collect_durable_cli_assignments_in_tx(
                            conn,
                            worktree_id=placement_worktree_id,
                            target_keys=target_keys,
                            exclude=exclude_set,
                            local_machine=local_host,
                            foreign_machines=foreign_hosts,
                            live_canonical_overrides=live_overrides,
                        )
                        pending = {
                            wt_k: {
                                s_id: rev
                                for s_id, rev in rev_map.items()
                                if (wt_k, s_id, rev) not in verified_durable
                            }
                            for wt_k, rev_map in durable_map.items()
                        }
                        pending = {wt_k: rev_map for wt_k, rev_map in pending.items() if rev_map}
                        if pending:
                            unverified_durable = pending
                            retry_needed = True
                    if not retry_needed:
                        conn.execute(statement, parameters)
                        # Handoff replacement preserves the active predecessor's ownership
                        # reservation until link_succession commits, so a failed successor
                        # spawn never exposes the live predecessor's worktree to CLI races.
                        if not exclude_session_ids:
                            if not allow_additional_anchor:
                                from .placement_resume import fence_stale_live_sessions_in_tx

                                fence_stale_live_sessions_in_tx(
                                    conn,
                                    worktree_id=placement_worktree_id,
                                    dir_keys=explicit_keys | anchor_keys,
                                    exclude=exclude_set,
                                    local_machine=local_host,
                                    foreign_machines=foreign_hosts,
                                    live_canonical_overrides=live_overrides,
                                )
                            if placement_worktree_id is not None and not allow_additional_anchor:
                                conn.execute(
                                    "INSERT OR REPLACE INTO worktree_ownership "
                                    "(worktree_id, session_id, reserved_at, updated_at) VALUES (?, ?, ?, ?)",
                                    (placement_worktree_id, session_id, now, now),
                                )
                            if canonical_dir_owner is not None:
                                conn.execute(
                                    "INSERT OR REPLACE INTO worktree_ownership "
                                    "(worktree_id, session_id, reserved_at, updated_at) VALUES (?, ?, ?, ?)",
                                    (canonical_dir_owner, session_id, now, now),
                                )
                        elif not allow_additional_anchor:
                            # Preserve an active predecessor's row untouched on launch failure,
                            # while acquiring any already-free reservation immediately.
                            if placement_worktree_id is not None:
                                conn.execute(
                                    "INSERT OR IGNORE INTO worktree_ownership "
                                    "(worktree_id, session_id, reserved_at, updated_at) VALUES (?, ?, ?, ?)",
                                    (placement_worktree_id, session_id, now, now),
                                )
                            if canonical_dir_owner is not None:
                                conn.execute(
                                    "INSERT OR IGNORE INTO worktree_ownership "
                                    "(worktree_id, session_id, reserved_at, updated_at) VALUES (?, ?, ?, ?)",
                                    (canonical_dir_owner, session_id, now, now),
                                )
                        if _on_create is not None:
                            _on_create(conn)
                if not retry_needed:
                    return
                if _defer_durable_cli_check:
                    raise DurableCliVerificationRequired(unverified_durable)
            from .placement_admission import PlacementAdmissionError

            raise PlacementAdmissionError(
                "placement_assigned",
                "Durable CLI placement assignments changed concurrently during admission",
                worktree_id=placement_worktree_id,
            )
        if _on_create is not None:
            with self._runtime_transaction(write=True, full_sync=True, membership=True) as conn:
                conn.execute(statement, parameters)
                _on_create(conn)
            return
        self._execute_runtime_admitted_write(
            statement, parameters, runtime_admission, membership=True,
        )

    def update_session_status(
        self, session_id: str, status: str, now: float, pid: int | None = None
    ) -> None:
        self = cast("Database", self)
        if pid is not None:
            self.execute_write(
                "UPDATE sessions SET status=?, pid=?, updated_at=? WHERE id=?",
                (status, pid, now, session_id),
                membership=True,
            )
        else:
            self.execute_write(
                "UPDATE sessions SET status=?, pid=NULL, updated_at=? WHERE id=?",
                (status, now, session_id),
                membership=True,
            )

    def retain_worktree_for_exact_end(
        self, session_id: str, *, revision: int | None = None, prepare: Callable[[], int] | None = None,
        write_guard: EndRecoveryWriteGuard | None = None,
    ) -> int:
        from .db_end_retirement import retain_assignment

        self = cast("Database", self)
        with ExitStack() as guard, self._runtime_transaction(write=True, full_sync=True, membership=True) as conn:
            if write_guard is not None:
                guard.enter_context(write_guard())
            return retain_assignment(conn, session_id, revision=prepare() if prepare is not None else revision)

    def withdraw_exact_end_worktree_hold(
        self, session_id: str, revision: int, *, write_guard: EndRecoveryWriteGuard | None = None,
    ) -> None:
        from .db_end_retirement import withdraw_assignment

        self = cast("Database", self)
        with ExitStack() as guard:
            with self._runtime_transaction(write=True, full_sync=True, membership=True) as conn:
                # Take the route lock after the legacy write lock and hold it through commit.
                if write_guard is not None:
                    guard.enter_context(write_guard())
                withdraw_assignment(conn, session_id, revision)

    def exact_end_worktree_held(self, session_id: str) -> bool:
        from .db_end_retirement import retirement_held

        return retirement_held(cast("Database", self)._get_conn(), session_id=session_id)

    def update_session_stopped(
        self, session_id: str, now: float, background_recovery_enabled: bool,
    ) -> bool:
        """Atomically persist STOPPED status + the dormancy gate together.

        Two separate writes (status, then the gate) could leave a row
        durably 'stopped' but still recovery-enabled if the daemon is
        interrupted between them -- an interrupted stop must stay
        conservatively dormant (review of #3058).
        """
        self = cast("Database", self)
        if self.read_only:
            raise PermissionError("Read-only database cannot execute writes")
        conn = self._get_conn()
        with self._write_lock:
            try:
                conn.execute(
                    "UPDATE sessions SET status='stopped', pid=NULL, "
                    "background_recovery_enabled=CASE WHEN ?=1 "
                    "AND cold_recovery_stop_token IS NULL "
                    "AND runtime_custody_json IS NULL THEN 1 ELSE 0 END, "
                    "updated_at=? WHERE id=?",
                    (1 if background_recovery_enabled else 0, now, session_id),
                )
                row = conn.execute(
                    "SELECT background_recovery_enabled FROM sessions WHERE id=?",
                    (session_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(session_id)
                conn.commit()
                return bool(row["background_recovery_enabled"])
            except BaseException:
                conn.rollback()
                raise

    def update_session_acp_id(self, session_id: str, acp_session_id: str) -> None:
        """Persist the ACP session ID for resume support."""
        self = cast("Database", self)
        self.execute_write(
            "UPDATE sessions SET acp_session_id=? WHERE id=?",
            (acp_session_id, session_id),
            membership=True,
        )

    def has_stopped_host_receipt(self, observed: dict[str, Any], record: HostRecord) -> bool:
        """Read-only prefilter; retirement must recheck the receipt under both locks."""
        from .host_exit_history import matches_stopped_receipt, stopped_event

        self = cast("Database", self)
        if (observed["status"] != "stopped" or observed["id"] != record.session_id
                or not observed.get("acp_session_id") or record.boundary != "local"):
            return False
        receipt = stopped_event(record, observed["acp_session_id"], observed["created_at"])
        return matches_stopped_receipt(self._get_conn(), record.session_id, receipt, observed["updated_at"])

    def settle_exited_inherited_host(self, observed: dict[str, Any], record: HostRecord) -> bool:
        """Close ordinary interrupted work, under the exact exited Host's retirement lock."""
        from .host_exit_history import matches_stopped_receipt, reconcile_idle, stopped_event, terminal_outcome
        from .status_store import StatusStore

        self = cast("Database", self)
        sid = observed["id"]
        if sid != record.session_id or not observed.get("acp_session_id") or record.boundary != "local":
            return False
        receipt = stopped_event(record, observed["acp_session_id"], observed["created_at"])
        self.flush()
        now = time.time()
        with self._runtime_transaction(write=True, membership=True) as conn:
            held = self._retained_recovery_held_predicate(conn)
            current = conn.execute(
                "SELECT status,pid,background_recovery_enabled,updated_at FROM sessions "
                "WHERE id=? AND acp_session_id=? AND created_at=? AND target_type='local' "
                "AND (pid IS NULL OR pid=?) AND cold_recovery_stop_token IS NULL "
                "AND runtime_custody_json IS NULL AND NOT EXISTS (SELECT 1 FROM cold_outages WHERE session_id=?) "
                "AND NOT EXISTS (SELECT 1 FROM turns WHERE session_id=? AND completed_at IS NULL AND "
                "(runtime_custody_json IS NOT NULL OR native_handoff_json IS NOT NULL OR "
                "native_admission_json IS NOT NULL OR acquisition_delivery_id IS NOT NULL)) "
                f"AND NOT ({held})",
                (sid, observed["acp_session_id"], observed["created_at"], record.child_pid, sid, sid),
            ).fetchone()
            if current is None:
                return False
            turns = conn.execute(
                "SELECT turn_index,started_at FROM turns WHERE session_id=? AND completed_at IS NULL LIMIT 2", (sid,),
            ).fetchall()
            if current["status"] == "stopped" and current["pid"] is None and not current["background_recovery_enabled"]:
                return not turns and matches_stopped_receipt(conn, sid, receipt, current["updated_at"])
            if (current["status"] not in ("running", "idle") or current["status"] != observed["status"]
                or not current["background_recovery_enabled"] or current["updated_at"] != observed["updated_at"]
                or len(turns) > 1):
                return False
            events = [("session_state_changed", receipt)]
            turn = conn.execute(
                "SELECT turn_index,started_at,completed_at,stop_reason,"
                "(runtime_custody_json IS NULL AND native_handoff_json IS NULL AND "
                "native_admission_json IS NULL AND acquisition_delivery_id IS NULL) AS ordinary "
                "FROM turns WHERE session_id=? ORDER BY turn_index DESC LIMIT 1", (sid,),
            ).fetchone()
            if turn is not None:
                if (not turn["ordinary"] or turn["started_at"] is None
                    or (turns and turns[0]["turn_index"] != turn["turn_index"])):
                    return False
                try:
                    outcome = terminal_outcome(conn, sid, turn)
                except ValueError:
                    return False
                if turn["completed_at"] is not None and (outcome is None or turn["stop_reason"] != outcome.reason):
                    return False
                if outcome is not None:
                    if not reconcile_idle(self, conn, sid, outcome):
                        return False
                if turn["completed_at"] is None:
                    if outcome is None:
                        events.insert(0, ("turn_complete", '{"stop_reason":"interrupted"}'))
                        reason, finished = "interrupted", now
                    else:
                        reason, finished = outcome.reason, outcome.timestamp
                    conn.execute("UPDATE turns SET stop_reason=?,completed_at=? WHERE session_id=? AND turn_index=?",
                                 (reason, finished, sid, turn["turn_index"]))
            conn.execute("UPDATE sessions SET status='stopped',pid=NULL,background_recovery_enabled=0,updated_at=? "
                         "WHERE id=?", (now, sid))
            for kind, body in events:
                inserted = conn.execute(
                    "INSERT INTO events (session_id,event_id,event_type,data_json,timestamp) "
                    "SELECT ?,COALESCE(MAX(event_id),0)+1,?,?,? FROM events WHERE session_id=? RETURNING event_id",
                    (sid, kind, body, now, sid),
                ).fetchone()
                if kind == "turn_complete":
                    StatusStore(self).publish(
                        sid, "idle", f"host-exit:{sid}:{observed['acp_session_id']}:{inserted[0]}",
                        transaction=conn, observed_at=now, evidence="historical_transition",
                    )
        return True

    def update_session_background_recovery(
        self, session_id: str, enabled: bool, *, expected_stop_token: str | None = None,
    ) -> bool:
        """Persist recovery permission only if no newer durable stop forbids it."""
        from .cold_outages import defer_background_recovery
        from .managed_stop_state import TOKEN_FAMILY

        self = cast("Database", self)
        if defer_background_recovery(self, session_id, enabled, expected_stop_token):
            enabled = False
        cursor = self.execute_write(
            "UPDATE sessions SET background_recovery_enabled=? WHERE id=? "
            "AND (?=0 OR (cold_recovery_stop_token IS ? AND runtime_custody_json IS NULL "
            "AND (cold_recovery_stop_token IS NULL OR instr(cold_recovery_stop_token,?)<>1)))",
            (1 if enabled else 0, session_id, 1 if enabled else 0, expected_stop_token, TOKEN_FAMILY),
        )
        return enabled and cursor.rowcount == 1

    def request_cold_recovery_stop(self, session_id: str, *, exact_stop: bool = False) -> str:
        """Persist fresh stop intent before teardown can yield to recovery."""
        from .managed_stop_state import TOKEN_FAMILY, TOKEN_PREFIX, require_reader_support

        self = cast("Database", self)
        if exact_stop:
            from .managed_stop_state import require_writer_support

            require_writer_support()
        if self.read_only:
            raise PermissionError("Read-only database cannot execute writes")
        self.flush()
        with self._write_lock:
            conn = self._get_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT cold_recovery_stop_token FROM sessions WHERE id=?", (session_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(session_id)
                previous = row["cold_recovery_stop_token"]
                try:
                    require_reader_support(previous)
                except ValueError as exc:
                    raise RuntimeError(str(exc)) from exc
                token = uuid.uuid4().hex
                # Renew an existing contract even while new exact-stop writes are disabled.
                if exact_stop or previous is not None and previous.startswith(TOKEN_FAMILY):
                    token = TOKEN_PREFIX + token
                conn.execute(
                    "UPDATE sessions SET cold_recovery_stop_token=?, "
                    "background_recovery_enabled=0 WHERE id=?",
                    (token, session_id),
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return token

    def clear_cold_recovery_stop(self, session_id: str, expected_token: str | None) -> bool:
        """Clear only the stop intent observed by an admitted manual resume."""
        self = cast("Database", self)
        cursor = self.execute_write(
            "UPDATE sessions SET cold_recovery_stop_token=NULL "
            "WHERE id=? AND cold_recovery_stop_token IS ?",
            (session_id, expected_token),
        )
        return cursor.rowcount == 1

    def update_session_target(
        self, session_id: str, target_json: str, target_dir: str | None = None,
    ) -> None:
        """Persist updated target (e.g. after spawn resolves worktree_id/cwd)."""
        self = cast("Database", self)
        self.execute_write(
            "UPDATE sessions SET target_json=?, target_dir=? WHERE id=?",
            (target_json, target_dir, session_id),
            membership=True,
        )

    def update_session_usage(
        self,
        session_id: str,
        *,
        context_size: int | None = None,
        context_used: int | None = None,
        usage_model: str | None = None,
        now: float,
    ) -> None:
        """Persist the latest context window usage for a session."""
        self = cast("Database", self)
        self.execute_write(
            "UPDATE sessions SET context_size=?, context_used=?, "
            "usage_model=?, last_usage_at=?, updated_at=? WHERE id=?",
            (context_size, context_used, usage_model, now, now, session_id),
        )

    def link_succession(
        self, predecessor_id: str, successor_id: str, now: float
    ) -> None:
        """Record a two-way handoff link between a predecessor and its successor.

        Stamps ``successor_id``/``handoff_at`` on the retiring predecessor and
        ``predecessor_id`` on the fresh successor, clears ``placement_replaces``
        on the successor, and transfers ``worktree_ownership`` in one atomic
        transaction so a partial failure can never strand the placement.
        """
        self = cast("Database", self)
        with self._runtime_transaction(write=True) as conn:
            from .db_end_retirement import retirement_held

            if retirement_held(conn, session_id=predecessor_id):
                raise RuntimeError("Exact end still owns the predecessor worktree assignment")
            conn.execute(
                "UPDATE sessions SET successor_id=?, handoff_at=?, "
                "config_json=CASE WHEN json_valid(config_json)=1 "
                "THEN json_remove(config_json, '$.placement_reactivated') ELSE config_json END, "
                "updated_at=? WHERE id=?",
                (successor_id, now, now, predecessor_id),
            )
            conn.execute(
                "UPDATE sessions SET predecessor_id=?, "
                "config_json=CASE WHEN json_valid(config_json)=1 "
                "THEN json_remove(config_json, '$.placement_replaces') ELSE config_json END, "
                "updated_at=? WHERE id=?",
                (predecessor_id, now, successor_id),
            )
            conn.execute(
                "UPDATE worktree_ownership SET session_id=?, updated_at=? WHERE session_id=?",
                (successor_id, now, predecessor_id),
            )

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        self = cast("Database", self)
        rows = self.execute_read("SELECT * FROM sessions WHERE id=?", (session_id,))
        if rows:
            return dict(rows[0])
        return None

    def list_sessions(self, status: str | None = None) -> list[dict[str, Any]]:
        self = cast("Database", self)
        if status:
            rows = self.execute_read(
                "SELECT * FROM sessions WHERE status=? ORDER BY updated_at DESC",
                (status,),
            )
        else:
            rows = self.execute_read(
                "SELECT * FROM sessions ORDER BY updated_at DESC"
            )
        return [
            dict(r)
            for r in rows
            if not self._is_core_v2_target_json(r["target_json"])
        ]

    def delete_session(
        self, session_id: str, *, release_ownership: bool = False,
        write_guard: EndRecoveryWriteGuard | None = None,
        prepare_retirement: Callable[[sqlite3.Connection], bool] | None = None,
        retirement_deadline: float | None = None,
        retirement_committed: Callable[[], None] | None = None,
    ) -> None:
        from .db_end_retirement import release_or_transfer_worktree_ownership_in_tx, remove_retirement_hold_for_deletion

        self = cast("Database", self)
        if retirement_deadline is None:
            self.flush()
        else:
            self.flush_session_until(session_id, retirement_deadline)
        with self._write_connection(nowait=retirement_deadline is not None) as conn, ExitStack() as guard:
            previous_sync = int(conn.execute("PRAGMA synchronous").fetchone()[0]) if release_ownership else None
            if previous_sync is not None:
                conn.execute("PRAGMA synchronous=FULL")
            try:
                conn.execute("BEGIN IMMEDIATE")
                if write_guard is not None:
                    guard.enter_context(write_guard())
                recovery_held = self._retained_recovery_held_predicate(conn)
                if conn.execute(
                    "SELECT 1 FROM sessions WHERE id=? AND "
                    f"(runtime_custody_json IS NOT NULL OR ({recovery_held})) "
                    "UNION ALL SELECT 1 FROM turns WHERE session_id=? "
                    "AND runtime_custody_json IS NOT NULL",
                    (session_id, session_id),
                ).fetchone() is not None:
                    from .runtime_custody import RuntimeCustodyError

                    raise RuntimeCustodyError("Retained runtime custody requires outcome reconciliation")
                if prepare_retirement is not None and not prepare_retirement(conn):
                    conn.rollback()
                    return
                remove_retirement_hold_for_deletion(
                    conn, session_id, release_ownership=release_ownership,
                    retirement_prepared=prepare_retirement is not None,
                )
                # Child rows must precede the FK-protected parent deletion.
                conn.execute("DELETE FROM events WHERE session_id=?", (session_id,))
                conn.execute("DELETE FROM turns WHERE session_id=?", (session_id,))
                conn.execute(
                    "DELETE FROM delivery_cursors WHERE session_id=?", (session_id,)
                )
                conn.execute(
                    "DELETE FROM delivery_cursor_invalidations WHERE session_id=?",
                    (session_id,),
                )
                from .managed_messages import removed

                removed(conn, session_id)
                conn.execute("DELETE FROM pending_prompts WHERE session_id=?", (session_id,))
                if release_ownership:
                    release_or_transfer_worktree_ownership_in_tx(conn, session_id=session_id)
                conn.execute("DELETE FROM sessions WHERE id=?", (session_id,))
                conn.commit()
                if retirement_committed is not None:
                    retirement_committed()
            except BaseException:
                conn.rollback()
                raise
            finally:
                if previous_sync is not None:
                    conn.execute(f"PRAGMA synchronous={previous_sync:d}")


def find_anchor_cli_custody_holder_in_tx(
    conn: Any,
    *,
    anchor_keys: frozenset[str],
    anchor_key: str | None,
    exclude: set[str],
    local_machine: str,
    foreign_machines: frozenset[str],
    live_canonical_overrides: Any,
) -> str | None:
    """Return a local CLI anchor owner ID holding retained ``live_messages`` custody, if any."""
    from .placement_admission import lexical_path_key
    from .placement_locality import _is_local_live_row

    cli_ids: set[str] = set()
    for table in ("live_sessions", "cli_placement_assignments"):
        try:
            rows = conn.execute(
                f"SELECT session_id, worktree_id, cwd, canonical_cwd, machine, venue FROM {table}"
            ).fetchall()
        except Exception:
            rows = []
        for row in rows:
            sid = row["session_id"]
            if (
                not sid
                or sid in exclude
                or not _is_local_live_row(dict(row), local_machine, foreign_machines=foreign_machines)
            ):
                continue
            matches_wt = bool(anchor_key and row["worktree_id"] == anchor_key)
            r_dirs = {
                d
                for d in (
                    lexical_path_key(row["cwd"]),
                    lexical_path_key(row["canonical_cwd"]),
                    lexical_path_key(live_canonical_overrides.get(sid)),
                )
                if d is not None
            }
            if matches_wt or (anchor_keys and bool(r_dirs & anchor_keys)):
                cli_ids.add(str(sid))
    if not cli_ids:
        return None
    placeholders = ",".join("?" * len(cli_ids))
    try:
        alias_rows = conn.execute(
            f"SELECT alias_session_id, target_session_id FROM live_session_aliases "
            f"WHERE alias_session_id IN ({placeholders}) OR target_session_id IN ({placeholders})",
            (*cli_ids, *cli_ids),
        ).fetchall()
        for arow in alias_rows:
            for col in ("alias_session_id", "target_session_id"):
                val = arow[col]
                if isinstance(val, str) and val and val not in exclude:
                    cli_ids.add(val)
    except Exception:
        pass
    msg_cols = {r[1] for r in conn.execute("PRAGMA table_info(live_messages)").fetchall()}
    clauses = [
        f"{col} IS NOT NULL"
        for col in ("runtime_custody_json", "handoff_json", "producer_target_json")
        if col in msg_cols
    ]
    if "disposition_json" in msg_cols:
        clauses.append(
            "(disposition_json IS NOT NULL AND json_valid(disposition_json) = 1 "
            "AND json_extract(disposition_json, '$.state') = 'started')"
        )
    if not clauses:
        return None
    ph2 = ",".join("?" * len(cli_ids))
    held = conn.execute(
        f"SELECT session_id FROM live_messages WHERE session_id IN ({ph2}) "
        f"AND ({' OR '.join(clauses)}) LIMIT 1",
        tuple(cli_ids),
    ).fetchone()
    return str(held["session_id"]) if held is not None else None

