"""Restricted observation of an exact Bridge session through a native owner channel."""

from __future__ import annotations

import asyncio
import math
import os
import sqlite3
import stat
import sys
import threading
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import closing, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI
from zdd import routing
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError, Refusal, read_frame, write_frame
from zdd.private_receiver import GuardedChannel
from zdd.routing import Endpoint

from . import session_current_requests, session_observations
from .events import EventLog
from .session_observation_contract import ObservationError, Selection, text

if TYPE_CHECKING:
    from .runtime_controls import RuntimeControls


@dataclass(frozen=True)
class ContinuityRead:
    """Locally admitted identities; the wire cannot select another session."""

    active: Endpoint
    session: Selection
    message_id: int


@dataclass(frozen=True)
class ContinuitySample:
    database: Path = field(repr=False)
    identity: tuple[int, int]
    witness: dict[str, object] = field(repr=False)


def _session_witness(app: FastAPI, read: ContinuityRead, deadline: Deadline) -> dict[str, object]:
    try:
        text(read.session.session_id, "session")
        text(read.session.worktree_id, "worktree")
        if read.session.project is not None:
            text(read.session.project, "project")
        if type(read.message_id) is not int or not 1 <= read.message_id < 1 << 63:
            raise PrivateIPCError(Refusal.AUTHORITY)
        deadline.remaining()
        manager = app.state.session_manager
        session = manager.get_session(read.session.session_id, exact=True)
        if (
            session is None or session.session_id != read.session.session_id
            or session.target.worktree_id != read.session.worktree_id or session.target.project != read.session.project
            or read.session.head_session_id is not None or not isinstance(session.event_log, EventLog)
        ):
            raise PrivateIPCError(Refusal.AUTHORITY)
        durable = text(session.acp_session_id, "durable session")
        generation = text(manager._generation_id, "hosting generation")
        known = session_observations.KnownSource(
            session.event_log, {"durable_session_id": durable}, "owned", session,
        )
        requests = session_current_requests.snapshot(known)
        if requests["availability"] != "observed" or requests["completeness"] != "complete":
            raise PrivateIPCError(Refusal.UNAVAILABLE)
        deadline.remaining()
        return {
            "schema": "bridge.runtime-continuity-observation", "version": 1,
            "session_id": read.session.session_id, "durable_session_id": durable,
            "hosting_generation": generation, "receipt_id": read.message_id,
            "callback_incarnation": requests["client_incarnation"],
            "callback_revision": requests["revision"], "requests": requests["requests"],
        }
    except (ObservationError, sqlite3.Error, OSError, TypeError, ValueError):
        raise PrivateIPCError(Refusal.AUTHORITY) from None


def observe_owner(
    app: FastAPI, root: Path, read: ContinuityRead, endpoint: Endpoint, deadline: Deadline,
) -> ContinuitySample:
    expected = read.active.to_dict()

    def check_route() -> None:
        try:
            observed = routing.read_table(root, strict=True)
        except (OSError, RuntimeError, ValueError):
            raise PrivateIPCError(Refusal.AUTHORITY) from None
        active = observed.get("active") if observed is not None else None
        if type(active) is not dict or active != expected or any(
            type(active[key]) is not type(value) for key, value in expected.items()
        ):
            raise PrivateIPCError(Refusal.AUTHORITY)

    if read.active.generation <= 0 or replace(read.active, generation=0) != endpoint:
        raise PrivateIPCError(Refusal.AUTHORITY)
    check_route()
    result = _session_witness(app, read, deadline)
    original = app.state.db.owner_database_identity
    if original is None:
        raise PrivateIPCError(Refusal.AUTHORITY)
    database, identity = original
    if _database_identity(database) != identity:
        raise PrivateIPCError(Refusal.AUTHORITY)
    check_route()
    return ContinuitySample(database, identity, {**result, "receiver": expected})


def _database_identity(database: Path) -> tuple[int, int]:
    try:
        info = database.lstat()
    except OSError:
        raise PrivateIPCError(Refusal.UNAVAILABLE) from None
    if not stat.S_ISREG(info.st_mode):
        raise PrivateIPCError(Refusal.AUTHORITY)
    return info.st_dev, info.st_ino


def _read_receipt(sample: ContinuitySample, read: ContinuityRead, deadline: Deadline) -> str:
    def expired() -> int:
        try:
            deadline.remaining()
            return 0
        except PrivateIPCError:
            return 1

    try:
        deadline.remaining()
        if _database_identity(sample.database) != sample.identity:
            raise PrivateIPCError(Refusal.AUTHORITY)
        with closing(sqlite3.connect(sample.database.as_uri() + "?mode=ro", uri=True, timeout=0)) as conn:
            conn.set_progress_handler(expired, 32)
            row = conn.execute(
                "SELECT delivered_at, consumed_at FROM live_messages WHERE id=? AND session_id=? "
                "AND kind NOT LIKE 'control:%' AND disposition_json IS NULL",
                (read.message_id, read.session.session_id),
            ).fetchone()
        deadline.remaining()
        if row is None or _database_identity(sample.database) != sample.identity:
            raise PrivateIPCError(Refusal.AUTHORITY)
        return "consumed" if row[1] is not None else "sdk_accepted" if row[0] is not None else "admitted"
    except sqlite3.Error:
        deadline.remaining()
        raise PrivateIPCError(Refusal.UNAVAILABLE) from None


async def serve_continuity_read(
    controls: RuntimeControls, address: Path, *, peer: PeerIdentity, read: ContinuityRead, timeout: float,
) -> None:
    """One exact peer and read per owned Unix socket, with no wire registration."""
    if sys.platform != "linux" or type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 5:
        raise PrivateIPCError(Refusal.UNAVAILABLE)
    if type(peer) is not PeerIdentity or peer.principal != str(os.getuid()):
        raise PrivateIPCError(Refusal.AUTHORITY)
    from zdd.private_unix import UnixListener

    root = controls.continuity_root()
    parent = address.parent
    if not address.is_absolute() or parent.parent != root or parent.resolve(strict=True) != parent:
        raise PrivateIPCError(Refusal.AUTHORITY)
    directory = parent.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o077:
        raise PrivateIPCError(Refusal.AUTHORITY)
    loop = asyncio.get_running_loop()
    cancelled = threading.Event()
    deadline = Deadline(timeout, cancelled=cancelled)

    async def observe(channel: GuardedChannel) -> ContinuitySample:
        deadline.remaining()
        channel.check_peer(deadline)
        return controls.observe_continuity(read, deadline)

    with closing(UnixListener(address)) as listener:
        def exchange() -> None:
            with closing(listener.accept(deadline, expected=peer)) as channel:
                if read_frame(channel, deadline) != {"operation": "observe-continuity"}:
                    raise PrivateIPCError(Refusal.PROTOCOL)
                channel.check_peer(deadline)
                def sample() -> ContinuitySample:
                    pending = asyncio.run_coroutine_threadsafe(observe(channel), loop)
                    try:
                        return pending.result(timeout=deadline.remaining())
                    except FutureTimeout:
                        pending.cancel()
                        raise PrivateIPCError(Refusal.DEADLINE) from None
                    except BaseException:
                        pending.cancel()
                        raise

                before = sample()
                stage = _read_receipt(before, read, deadline)
                if sample() != before:
                    raise PrivateIPCError(Refusal.AUTHORITY)
                channel.check_peer(deadline)
                write_frame(channel, {**before.witness, "receipt_stage": stage}, deadline)

        worker = asyncio.create_task(asyncio.to_thread(exchange))
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancelled.set()
            with suppress(PrivateIPCError):
                await worker
            raise
