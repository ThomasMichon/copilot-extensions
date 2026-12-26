"""Publish startup identity and completion through the reservation transaction."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any

from .queue_records import SpawnReservation, SpawnState, Status, TaskError
from .queue_spawn_cooling import SpawnCoolingMixin, require_no_cooling


class SpawnCompletionMixin(SpawnCoolingMixin):
    def fence_spawn_startup(
        self, key: str, *, startup_revision: int, now: float | None = None,
    ) -> SpawnReservation:
        """Close terminal startup admission without releasing resource custody."""
        if type(startup_revision) is not int or startup_revision < 1:
            raise TaskError("startup fence requires the current startup revision")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM spawn_reservations WHERE key=?", (key,),
            ).fetchone()
            task = self._fetch(conn, row["task_id"]) if row else None
            if (
                row is None or task is None or task.status not in Status.CONCLUDED
                or row["startup_revision"] != startup_revision
                or row["state"] not in {SpawnState.SPAWNED, SpawnState.COLD}
                or not row["startup_complete"]
            ):
                raise TaskError("terminal startup changed or remains incomplete")
            require_no_cooling(row)
            if not row["startup_fenced"]:
                conn.execute(
                    "UPDATE spawn_reservations SET startup_fenced=1, updated_at=? WHERE key=?",
                    (self._now(now), key),
                )
            row = conn.execute(
                "SELECT * FROM spawn_reservations WHERE key=?", (key,),
            ).fetchone()
            conn.commit()
        return SpawnReservation._from_row(row)

    def record_staging_spawn(self, key: str, session_handle: str) -> SpawnReservation:
        """Persist an idle body before admission without making it claimable."""
        return self._update_reservation(
            key, to_state=SpawnState.RESERVING,
            allowed_from=frozenset({SpawnState.RESERVING}),
            session_handle=session_handle,
        )

    def record_spawn(
        self,
        key: str,
        *,
        session_handle: str | None = None,
        worktree: str | None = None,
        startup_complete: bool | None = None,
        startup_revision: int | None = None,
        cold_continuation_state: str | None = None,
        now: float | None = None,
        authority_expected: tuple[Any, ...] | None = None,
        ordinary_redrive: dict[str, Any] | None = None,
        pool_startup_retry: dict[str, Any] | None = None,
        cold_admission: Callable[[sqlite3.Connection], None] | None = None,
        cold_restarted: Callable[[sqlite3.Connection], None] | None = None,
    ) -> SpawnReservation:
        """Publish a body identity, optionally closing the launch caller.

        Only a successful launch return establishes ``startup_complete``;
        recovery promotion alone leaves the original caller unproven.
        A concurrent release retains its state and intent when that caller returns.
        Restarting a cold pool-bound body rechecks its lane inside the write
        transaction (``admit_cold_lane``); ``cold_admission`` validates the
        restarting caller (e.g. a wake's token and incarnation) under that same lock,
        and ``cold_restarted`` writes the caller's own bookkeeping in that same
        transaction only when the body actually restarts from ``cold``.
        """
        if startup_complete is not None and type(startup_complete) is not bool:
            raise TaskError("startup_complete must be a boolean")
        if startup_complete is not None and (
            type(startup_revision) is not int or startup_revision < 1
        ):
            raise TaskError("startup completion requires the current startup revision")
        if startup_complete and not (isinstance(session_handle, str) and session_handle.strip()):
            raise TaskError("startup completion requires an exact session handle")
        if cold_continuation_state is not None:
            if cold_continuation_state not in {"pending", "delivered", "ambiguous"}:
                raise TaskError(
                    "cold_continuation_state must be 'pending', 'delivered', or 'ambiguous'"
                )
            if startup_complete is True:
                raise TaskError("cannot set cold_continuation_state when completing startup")
            if type(startup_revision) is not int or startup_revision < 1:
                raise TaskError("cold_continuation_state requires the current startup revision")
        if ordinary_redrive is not None:
            from .ordinary_native_redrive import record_redrive

            if startup_complete is None or authority_expected is not None or startup_revision is None:
                raise TaskError("retained native redrive requires an explicit startup operation")
            return record_redrive(
                self, key, ordinary_redrive=ordinary_redrive,
                startup_complete=startup_complete, startup_revision=startup_revision,
                session_handle=session_handle, worktree=worktree, now=now,
            )
        from .pool_startup_retry_contract import session_handle as retry_handle
        if pool_startup_retry is not None and (
            ordinary_redrive is not None or authority_expected is not None
            or worktree != pool_startup_retry.get("worktree")
            or session_handle != retry_handle(pool_startup_retry)
        ):
            raise TaskError("pool retry requires its own exact publication operation")

        def authority_guard(row: sqlite3.Row) -> None:
            if startup_complete is True and not row["startup_complete"] and row["agent_info"]:
                import json

                marker = json.loads(row["agent_info"]).get("retained_redrive")
                if marker is not None and not (
                    isinstance(marker, dict) and type(marker.get("startup_revision")) is int
                    and 1 <= marker["startup_revision"] < row["startup_revision"]
                ):
                    raise TaskError("retained native redrive completion requires its exact operation")
            if row["state"] == SpawnState.RELEASING and (
                row["startup_fenced"]
                or row["startup_complete"] and session_handle != row["session_handle"]
            ):
                raise TaskError("released startup is fenced or already completed")
            if authority_expected is not None:
                from .ci_repair_spawn import authority_snapshot

                with self._connect() as probe:
                    task = self._fetch(probe, row["task_id"])
                    if task is None or authority_snapshot(probe, task) != authority_expected:
                        raise TaskError("CI repair authority changed before spawn publication")
            if row["state"] == SpawnState.COLD:
                from .queue_pool_recovery import admit_cold_lane
                if cold_admission is not None:
                    with self._connect() as probe:
                        cold_admission(probe)
                admit_cold_lane(self, row)
            if (
                startup_complete is None
                and cold_continuation_state is not None
                and (row["state"] != SpawnState.SPAWNED or row["startup_complete"])
            ):
                raise TaskError("cold_continuation_state update requires an incomplete spawned startup")

        def _tx_hook(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
            if cold_restarted is not None and row["state"] == SpawnState.COLD:
                cold_restarted(conn)
            if startup_complete is True:
                conn.execute(
                    "UPDATE spawn_reservations SET cold_continuation_state = NULL WHERE key = ?",
                    (key,),
                )
            elif cold_continuation_state is not None:
                conn.execute(
                    "UPDATE spawn_reservations SET cold_continuation_state = ? WHERE key = ?",
                    (cold_continuation_state, key),
                )

        return self._update_reservation(
            key,
            to_state=SpawnState.SPAWNED,
            allowed_from=frozenset({SpawnState.RESERVING, SpawnState.SPAWNED, SpawnState.COLD})
            | (frozenset({SpawnState.RELEASING}) if startup_complete is True or (
                pool_startup_retry is not None and pool_startup_retry.get("action") == "complete"
            ) else frozenset()),
            preserve_releasing=startup_complete is True or pool_startup_retry is not None,
            session_handle=session_handle,
            startup_complete=startup_complete,
            expected_startup_revision=startup_revision,
            worktree=worktree,
            exclusive_released=False,
            now=now,
            guard=authority_guard,
            pool_startup_retry=pool_startup_retry,
            in_transaction=_tx_hook,
        )
