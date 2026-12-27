"""Durable registration of a local Host whose launcher still holds its startup pipe."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import os
import stat
from typing import TYPE_CHECKING

from agent_remote_driver.session_host.startup_admission import write_startup_commit

from .host_record import HostIndexFenceError, is_retiring
from .host_record_v2 import is_v2

if TYPE_CHECKING:
    from ..hosted_transport_launch import HostedLaunchCustody
    from .host_index import HostIndex
    from .host_record import HostRecord
    from .index_writer import IndexJob


class StartupPublicationUnconfirmed(OSError):
    """The byte was sent; the index now owns either retirement or adoption."""


def abandoned_first_hosted_start(record: HostRecord, status: str, acp_session_id: str | None) -> bool:
    return (
        status == "failed" and not acp_session_id and record.boundary == "local"
        and record.extra.get("hosted_startup_handoff") is True
    )


async def finish_startup_registration(custody: HostedLaunchCustody, job: IndexJob) -> None:
    from .index_writer import index_job_outcome

    work, interrupted = await index_job_outcome(job)
    failure = None if work.cancelled() else work.exception()
    settled = not work.cancelled() and failure is None
    if isinstance(failure, StartupPublicationUnconfirmed) or interrupted and settled:
        custody.defer_startup_recovery()
    if interrupted:
        raise asyncio.CancelledError from failure
    if work.cancelled():
        raise RuntimeError("Host startup registration did not run")
    work.result()


def register_hosted_startup(index: HostIndex, record: HostRecord, writer: int) -> None:
    """Keep the first crash-durable record retirement-only until adoption is published."""
    if (
        record.boundary != "local" or is_v2(record) or is_retiring(record)
        or not record.nonce or not record.extra.get("hosted_transport")
        or not record.extra.get("host_process_start") or not record.extra.get("child_process_start")
    ):
        raise ValueError("Startup registration requires an exact pinned local Host")
    if not stat.S_ISFIFO(os.fstat(writer).st_mode):
        raise ValueError("Startup registration requires the retained pipe")
    session_id = record.session_id
    record.extra["hosted_startup_handoff"] = True
    acknowledged = False
    try:
        with index._locked_records() as txn:
            if index._unreadable(session_id, txn.undecodable):
                raise HostIndexFenceError("read")
            if session_id in txn.read:
                raise HostIndexFenceError("reserved", txn.read[session_id])
            # No other writer can act on the provisional retirement while this
            # transaction owns the index lock. A successor can only retire it.
            pending = replace(record, extra={**record.extra, "retiring": True})
            index._commit(txn, {**txn.read, session_id: pending}, durable=True)
            write_startup_commit(writer)
            acknowledged = True
            index._commit(txn, {**txn.read, session_id: record}, durable=True)
    except BaseException as exc:
        if not acknowledged:
            raise
        raise StartupPublicationUnconfirmed(
            "Host acknowledged; final index publication is unconfirmed",
        ) from exc
