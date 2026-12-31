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
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI
from zdd import routing
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError, Refusal, read_frame, write_frame
from zdd.private_receiver import GuardedChannel
from zdd.routing import Endpoint

from . import session_current_requests, session_observations
from .session_observation_contract import ObservationError, ReadRequest, Selection, text

if TYPE_CHECKING:
    from .runtime_controls import RuntimeControls


@dataclass(frozen=True)
class ContinuityRead:
    """Locally admitted identities; the wire cannot select another session."""

    active: Endpoint
    session: Selection
    message_id: int


def _session_witness(app: FastAPI, read: ContinuityRead, deadline: Deadline) -> dict[str, object]:
    try:
        text(read.session.session_id, "session")
        text(read.session.worktree_id, "worktree")
        if read.session.project is not None:
            text(read.session.project, "project")
        if type(read.message_id) is not int or not 1 <= read.message_id < 1 << 63:
            raise PrivateIPCError(Refusal.AUTHORITY)
        deadline.remaining()
        known = session_observations.admit(app.state, ReadRequest(read.session, False, False, None, 1))
        if known.registry != "owned" or not known.source["durable_session_id"]:
            raise PrivateIPCError(Refusal.AUTHORITY)
        requests = session_current_requests.snapshot(known)
        if requests["availability"] != "observed" or requests["completeness"] != "complete":
            raise PrivateIPCError(Refusal.UNAVAILABLE)
        deadline.remaining()
        receipt = app.state.db.live_message_receipt(read.session.session_id, read.message_id)
        if (
            type(receipt) is not dict or receipt.get("session_id") != read.session.session_id
            or receipt.get("message_id") != read.message_id
            or receipt.get("stage") not in ("admitted", "sdk_accepted", "consumed")
        ):
            raise PrivateIPCError(Refusal.AUTHORITY)
        deadline.remaining()
        return {
            "schema": "bridge.runtime-continuity-observation", "version": 1,
            "session_id": read.session.session_id, "durable_session_id": known.source["durable_session_id"],
            "hosting_generation": known.source["hosting_generation"], "receipt_id": read.message_id,
            "receipt_stage": receipt["stage"], "callback_incarnation": requests["client_incarnation"],
            "callback_revision": requests["revision"], "requests": requests["requests"],
        }
    except (ObservationError, sqlite3.Error, OSError, TypeError, ValueError):
        raise PrivateIPCError(Refusal.AUTHORITY) from None


def observe_owner(
    app: FastAPI, root: Path, read: ContinuityRead, endpoint: Endpoint, deadline: Deadline,
) -> dict[str, object]:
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
    check_route()
    return {**result, "receiver": expected}


async def serve_continuity_read(
    controls: RuntimeControls, address: Path, *, peer: PeerIdentity, read: ContinuityRead, timeout: float,
) -> None:
    """One exact peer and read per owned Unix socket, with no wire registration."""
    if sys.platform != "linux" or type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 5:
        raise PrivateIPCError(Refusal.UNAVAILABLE)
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

    async def observe(channel: GuardedChannel) -> dict[str, object]:
        deadline.remaining()
        channel.check_peer(deadline)
        return controls.observe_continuity(read, deadline)

    with closing(UnixListener(address)) as listener:
        def exchange() -> None:
            with closing(listener.accept(deadline, expected=peer)) as channel:
                if read_frame(channel, deadline) != {"operation": "observe-continuity"}:
                    raise PrivateIPCError(Refusal.PROTOCOL)
                channel.check_peer(deadline)
                pending = asyncio.run_coroutine_threadsafe(observe(channel), loop)
                try:
                    response = pending.result(timeout=deadline.remaining())
                except FutureTimeout:
                    pending.cancel()
                    raise PrivateIPCError(Refusal.DEADLINE) from None
                except BaseException:
                    pending.cancel()
                    raise
                channel.check_peer(deadline)
                write_frame(channel, response, deadline)

        worker = asyncio.create_task(asyncio.to_thread(exchange))
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancelled.set()
            with suppress(PrivateIPCError):
                await worker
            raise
