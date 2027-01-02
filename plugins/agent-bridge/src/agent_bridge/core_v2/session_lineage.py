"""Durable launch lineage that survives clearing the active launch on stop."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from typing import TYPE_CHECKING

from agent_bridge.committed_cleanup import run_held

from .actor_types import SessionStoppedError
from .transports import HostRegistration, TransportUnavailableError

if TYPE_CHECKING:
    from .actor import SessionActor
    from .operations import AsyncOperationCoordinator
    from .session_view import CoreV2SessionRecord, SessionRegistryStore

log = logging.getLogger(__name__)


def init_launch_lineage(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS v2_launch_lineage (
            session_id TEXT PRIMARY KEY, launch_id TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS v2_verified_launch_births (
            session_id TEXT NOT NULL, launch_id TEXT NOT NULL, created_at REAL NOT NULL,
            venue_id TEXT NOT NULL, pid INTEGER NOT NULL, ticks INTEGER NOT NULL,
            boot TEXT NOT NULL, pidns TEXT NOT NULL, PRIMARY KEY (session_id, launch_id)
        );
        CREATE TABLE IF NOT EXISTS v2_owned_launch_origins (
            session_id TEXT PRIMARY KEY, launch_id TEXT NOT NULL, created_at REAL NOT NULL, venue_id TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS v2_owned_launch_origin_delete
        AFTER DELETE ON v2_sessions
        BEGIN
            DELETE FROM v2_owned_launch_origins WHERE session_id = OLD.session_id;
        END;
        CREATE TRIGGER IF NOT EXISTS v2_verified_launch_birth_delete
        AFTER DELETE ON v2_sessions
        BEGIN
            DELETE FROM v2_verified_launch_births WHERE session_id = OLD.session_id;
        END;
        CREATE TRIGGER IF NOT EXISTS v2_launch_lineage_insert
        AFTER INSERT ON v2_sessions WHEN NEW.launch_id IS NOT NULL
        BEGIN
            INSERT INTO v2_launch_lineage VALUES (NEW.session_id, NEW.launch_id)
            ON CONFLICT(session_id) DO UPDATE SET launch_id=excluded.launch_id;
        END;
        CREATE TRIGGER IF NOT EXISTS v2_launch_lineage_update
        AFTER UPDATE OF launch_id ON v2_sessions WHEN NEW.launch_id IS NOT NULL
        BEGIN
            INSERT INTO v2_launch_lineage VALUES (NEW.session_id, NEW.launch_id)
            ON CONFLICT(session_id) DO UPDATE SET launch_id=excluded.launch_id;
        END;
        CREATE TRIGGER IF NOT EXISTS v2_owned_launch_origin_published
        AFTER UPDATE OF launch_id ON v2_sessions
        BEGIN
            DELETE FROM v2_owned_launch_origins
            WHERE session_id = NEW.session_id AND created_at = NEW.created_at AND venue_id = NEW.venue_id
                AND launch_id IN (OLD.launch_id, NEW.launch_id)
                AND EXISTS (SELECT 1 FROM v2_verified_launch_births b
                            WHERE b.session_id = v2_owned_launch_origins.session_id
                              AND b.launch_id = v2_owned_launch_origins.launch_id
                              AND b.created_at = v2_owned_launch_origins.created_at
                              AND b.venue_id = v2_owned_launch_origins.venue_id);
        END;
        CREATE TRIGGER IF NOT EXISTS v2_launch_lineage_delete
        AFTER DELETE ON v2_sessions
        BEGIN
            DELETE FROM v2_launch_lineage WHERE session_id = OLD.session_id;
        END;
        INSERT OR IGNORE INTO v2_launch_lineage
            SELECT session_id, launch_id FROM v2_sessions WHERE launch_id IS NOT NULL;
    """)


def _open_custody_db(uri: str) -> sqlite3.Connection:
    return sqlite3.connect(uri, uri=True, isolation_level=None)


def configure_end_launch_birth(
    actor: SessionActor, registry: SessionRegistryStore, record: CoreV2SessionRecord,
    coordinator: AsyncOperationCoordinator,
) -> None:
    """Keep process birth evidence for new authenticated launches, never a stop address."""
    actor.set_end_retirement_hold(record.exact_end_phase is not None)
    sid, created, venue = record.session_id, record.created_at, record.venue_id
    uri = registry._db_path.absolute().as_uri() + "?mode=rw"

    def own_launch(launch_id: str) -> bool:
        from .end_retirement import REGISTRY_RETIREMENT_PREDICATE

        try:
            with closing(_open_custody_db(uri)) as conn:
                conn.execute("PRAGMA synchronous=FULL")
                conn.execute("BEGIN IMMEDIATE")
                with coordinator._store.end_writer_admission():
                    inserted = conn.execute(
                        "INSERT INTO v2_owned_launch_origins AS o SELECT ?, ?, ?, ? "
                        "WHERE EXISTS (SELECT 1 FROM v2_sessions WHERE session_id=? AND created_at=? AND venue_id=? "
                        f"AND NOT ({REGISTRY_RETIREMENT_PREDICATE})) "
                        "ON CONFLICT(session_id) DO UPDATE SET launch_id=excluded.launch_id "
                        "WHERE o.created_at=excluded.created_at AND o.venue_id=excluded.venue_id "
                        "AND EXISTS (SELECT 1 FROM v2_launch_lineage l "
                        "WHERE l.session_id=o.session_id AND l.launch_id=o.launch_id)",
                        (sid, launch_id, created, venue, sid, created, venue),
                    ).rowcount == 1
                    conn.commit()
                    return inserted
        except (sqlite3.Error, TransportUnavailableError, TimeoutError):
            log.warning("Owned launch origin could not be retained", exc_info=True)
            return False

    def discard_unpublished(launch_id: str, *, retired: bool = False) -> bool:
        with closing(_open_custody_db(uri)) as conn:
            conn.execute("PRAGMA synchronous=FULL")
            return conn.execute(
                "DELETE FROM v2_owned_launch_origins AS o "
                "WHERE o.session_id=? AND o.launch_id=? AND o.created_at=? AND o.venue_id=? "
                "AND NOT EXISTS (SELECT 1 FROM v2_launch_lineage l WHERE l.session_id=o.session_id "
                "AND l.launch_id=o.launch_id) AND (? OR NOT EXISTS (SELECT 1 FROM v2_verified_launch_births b "
                "WHERE b.session_id=o.session_id AND b.launch_id=o.launch_id))",
                (sid, launch_id, created, venue, retired),
            ).rowcount == 1

    def has_unpublished(launch_id: str) -> bool:
        with closing(_open_custody_db(uri)) as conn:
            return conn.execute(
                "SELECT 1 FROM v2_owned_launch_origins o "
                "LEFT JOIN v2_launch_lineage l USING (session_id) "
                "WHERE o.session_id=? AND o.launch_id=? AND o.created_at=? AND o.venue_id=? "
                "AND o.launch_id IS NOT l.launch_id",
                (sid, launch_id, created, venue),
            ).fetchone() is not None

    def remember(reg: HostRegistration, *, retired: bool = False) -> HostRegistration | None:
        if (
            reg.session_id != sid or reg.host_pid <= 1 or not reg.host_start_ticks
            or not reg.boot_id or not reg.pidns
        ):
            return None
        proof = HostRegistration(
            sid, reg.launch_id, 0, reg.host_pid, reg.host_start_ticks, reg.boot_id, reg.pidns,
        )
        try:
            with closing(_open_custody_db(uri)) as conn:
                if retired:
                    conn.execute("PRAGMA busy_timeout=0")
                recorded = _read_launch_birth(conn, record, reg.launch_id)
                if recorded is not None:
                    return recorded if not retired or recorded == proof else None
                owned = conn.execute(
                    "SELECT 1 FROM v2_owned_launch_origins WHERE session_id=? AND launch_id=? "
                    "AND created_at=? AND venue_id=?", (sid, reg.launch_id, created, venue),
                ).fetchone()
                if owned is None and not retired:
                    return None
                conn.execute("PRAGMA synchronous=FULL")
                inserted = conn.execute(
                    "INSERT OR IGNORE INTO v2_verified_launch_births "
                    "SELECT ?, ?, ?, ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM v2_sessions s "
                    "WHERE s.session_id=? AND s.created_at=? AND s.venue_id=? "
                    "AND ((? AND s.launch_id=?) OR (NOT ? AND EXISTS (SELECT 1 FROM v2_owned_launch_origins o "
                    "WHERE o.session_id=s.session_id AND o.created_at=s.created_at AND o.venue_id=s.venue_id "
                    "AND o.launch_id=?))))",
                    (
                        sid, reg.launch_id, created, venue, reg.host_pid, reg.host_start_ticks,
                        reg.boot_id, reg.pidns, sid, created, venue, retired, reg.launch_id, retired, reg.launch_id,
                    ),
                ).rowcount
                recorded = proof if inserted == 1 else _read_launch_birth(conn, record, reg.launch_id)
                if recorded is None or (retired and recorded != proof):
                    raise TransportUnavailableError("launch-birth-unconfirmed")
                return recorded
        except sqlite3.Error as exc:
            log.warning("Verified launch birth could not be retained", exc_info=True)
            raise TransportUnavailableError("launch-birth-unconfirmed") from exc

    async def record_origin(launch_id: str) -> bool:
        return await coordinator._run_store(own_launch, launch_id)

    async def discard_origin(launch_id: str) -> bool:
        return await coordinator._run_store(discard_unpublished, launch_id)

    async def discard_retired_origin(launch_id: str) -> bool:
        return await coordinator._run_store(discard_unpublished, launch_id, retired=True)

    async def has_unpublished_origin(launch_id: str) -> bool:
        return await coordinator._run_store(has_unpublished, launch_id)

    async def record_birth(reg: HostRegistration) -> HostRegistration | None:
        return await coordinator._run_store(remember, reg)

    async def record_retired_birth(reg: HostRegistration) -> HostRegistration | None:
        def record() -> HostRegistration | None:
            with coordinator._store.end_writer_admission():
                return remember(reg, retired=True)

        return await coordinator._run_store(record)

    actor._record_launch_origin = record_origin
    actor._discard_launch_origin = discard_origin
    actor._discard_retired_launch_origin = discard_retired_origin
    actor._has_unpublished_launch_origin = has_unpublished_origin
    actor._remember_launch_birth = record_birth
    actor._remember_retired_birth = record_retired_birth
    if record.launch_id is not None:
        actor._verified_launch_birth = retained_launch_birth(registry, record, record.launch_id)


async def stop_interrupted_launch(actor: SessionActor, reg: HostRegistration) -> None:
    """An ordinary stop won the admission race for a launch that never bound."""
    try:
        stopped = await actor._transport.stop_host(reg)
    except TransportUnavailableError:
        stopped = False
    if not stopped:
        actor._registration, actor._launch_id, actor._confirmed_stopped = reg, reg.launch_id, False
        return
    await settle_retired_launch_origin(actor, reg)


async def settle_after_ordinary_stop(actor: SessionActor, reg: HostRegistration) -> None:
    if actor._ensure_lock.locked():
        actor._retired_launches_pending[reg.launch_id] = reg
    else:
        await settle_retired_launch_origin(actor, reg)


def require_reap_identity(actor: SessionActor, reg: HostRegistration | None) -> bool:
    known = actor._verified_launch_birth
    if (
        actor._remember_retired_birth is None or actor._launch_id is None
        or (known is not None and known.launch_id == actor._launch_id)
    ):
        return False
    if (
        reg is None or reg.session_id != actor.session_id or reg.launch_id != actor._launch_id
        or reg.host_pid <= 1 or not reg.host_start_ticks or not reg.boot_id or not reg.pidns
    ):
        from agent_bridge.session_manager import SessionBusyError

        actor._confirmed_stopped = False
        raise SessionBusyError(actor.session_id, ["retirement_proof_unconfirmed"])
    return True


async def ordinary_reap(actor: SessionActor, reg: HostRegistration, *, prove_published_birth: bool) -> bool:
    persist = actor._remember_retired_birth
    if not prove_published_birth or persist is None:
        stopped = await actor._transport.stop_host(reg)
        if stopped:
            await settle_after_ordinary_stop(actor, reg)
        return stopped

    from agent_bridge.session_manager import SessionBusyError

    try:
        registrations = await actor._list_end_registrations()
        if registrations:
            if (
                registrations != [reg] or actor._launch_id != reg.launch_id
                or actor._closing or actor._active_detaches or actor._ensure_lock.locked()
                or actor._registration not in (None, reg)
            ):
                raise TransportUnavailableError("session-end-launch-changed")
            actor._registration = reg
            if not await actor._transport.stop_host(reg):
                return False
        await actor._confirm_previous_end(reg)
        proof, interrupted = await run_held(lambda: persist(reg), "ordinary-reap-proof")
        if interrupted:
            raise asyncio.CancelledError
        if proof is None:
            raise TransportUnavailableError("session-end-retained-process-unconfirmed")
    except (TransportUnavailableError, OSError, sqlite3.Error) as exc:
        raise SessionBusyError(actor.session_id, ["retirement_proof_unconfirmed"]) from exc
    actor._verified_launch_birth = proof
    return True


@asynccontextmanager
async def ensure_launch_custody(actor: SessionActor) -> AsyncIterator[None]:
    async with actor._ensure_lock:
        pending = actor._retired_launches_pending
        stopped: SessionStoppedError | None = None
        try:
            try:
                yield
            except SessionStoppedError as exc:
                stopped = exc
            # Only a settled or cleanly interrupted ensure proves local attachment cleanup.
            while pending:
                _, reg = pending.popitem()
                await settle_retired_launch_origin(actor, reg)
            if stopped is not None:
                raise stopped
        finally:
            pending.clear()


async def settle_retired_launch_origin(actor: SessionActor, reg: HostRegistration) -> None:
    transport = actor._transport
    discard = actor._discard_retired_launch_origin
    unpublished = actor._has_unpublished_launch_origin
    strict = getattr(transport, "list_registrations_for_end", None)
    confirm = getattr(transport, "confirm_end_absence", None)
    if discard is None or unpublished is None or not callable(strict) or not callable(confirm):
        return

    async def settle_origin() -> bool:
        if not await unpublished(reg.launch_id):
            return False
        registrations = await strict(reg.session_id)
        if any(other.launch_id == reg.launch_id for other in registrations):
            return False
        return bool(await confirm(reg.session_id, reg)) and await discard(reg.launch_id)

    _, interrupted = await run_held(settle_origin, "retired-unpublished-launch")
    if interrupted:
        raise asyncio.CancelledError


def retained_launch_birth(
    registry: SessionRegistryStore, record: CoreV2SessionRecord, launch_id: str,
) -> HostRegistration | None:
    with registry._lock:
        return _read_launch_birth(registry._conn, record, launch_id)


def _read_launch_birth(
    conn: sqlite3.Connection, record: CoreV2SessionRecord, launch_id: str,
) -> HostRegistration | None:
    row = conn.execute(
        "SELECT pid, ticks, boot, pidns FROM v2_verified_launch_births "
        "WHERE session_id = ? AND launch_id = ? AND created_at = ? AND venue_id = ?",
        (record.session_id, launch_id, record.created_at, record.venue_id),
    ).fetchone()
    if row is None:
        return None
    return HostRegistration(record.session_id, launch_id, 0, *row)


def last_launch(registry: SessionRegistryStore, session_id: str) -> str | None:
    with registry._lock:
        row = registry._conn.execute(
            "SELECT launch_id FROM v2_launch_lineage WHERE session_id=?", (session_id,),
        ).fetchone()
    return str(row[0]) if row is not None else None


def unresolved_launch_origin(registry: SessionRegistryStore, session_id: str) -> str | None:
    with registry._lock:
        row = registry._conn.execute(
            "SELECT o.launch_id FROM v2_owned_launch_origins o "
            "JOIN v2_sessions s USING (session_id, created_at, venue_id) "
            "LEFT JOIN v2_launch_lineage l USING (session_id) "
            "WHERE s.session_id=? AND o.launch_id IS NOT l.launch_id",
            (session_id,),
        ).fetchone()
    return str(row[0]) if row is not None else None


def require_resolved_launch_origin(registry: SessionRegistryStore, session_id: str) -> None:
    """A pre-dispatch origin is a hold, not an address or proof of absence."""
    if unresolved_launch_origin(registry, session_id) is not None:
        raise TransportUnavailableError("session-end-launch-origin-unconfirmed")


def require_resolved_reap_origin(origin: str | None, session_id: str) -> None:
    from agent_bridge.session_manager import SessionBusyError

    if origin is not None:
        raise SessionBusyError(session_id, ["unresolved_launch_origin"])


def last_launches(registry: SessionRegistryStore, session_ids: list[str]) -> dict[str, str]:
    with registry._lock:
        rows = registry._conn.execute(
            "SELECT lineage.session_id, lineage.launch_id FROM json_each(?) AS targets "
            "JOIN v2_launch_lineage AS lineage ON lineage.session_id = targets.value",
            (json.dumps(session_ids),),
        ).fetchall()
    return {str(row[0]): str(row[1]) for row in rows}
