"""Durable registration of a local Host whose launcher still holds its startup pipe."""
from __future__ import annotations

from dataclasses import replace
import os
import stat
from typing import TYPE_CHECKING

from agent_remote_driver.session_host.startup_admission import write_startup_commit

from .host_record import HostIndexFenceError, is_retiring
from .host_record_v2 import is_v2

if TYPE_CHECKING:
    from .host_index import HostIndex
    from .host_record import HostRecord


def register_hosted_startup(index: HostIndex, record: HostRecord, writer: int) -> None:
    """Keep an interrupted registration non-adoptable until both steps commit."""
    if (
        record.boundary != "local" or is_v2(record) or is_retiring(record)
        or not record.nonce or not record.extra.get("hosted_transport")
        or not record.extra.get("host_process_start") or not record.extra.get("child_process_start")
    ):
        raise ValueError("Startup registration requires an exact pinned local Host")
    if not stat.S_ISFIFO(os.fstat(writer).st_mode):
        raise ValueError("Startup registration requires the retained pipe")
    session_id = record.session_id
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
        index._commit(txn, {**txn.read, session_id: record}, durable=True)
    index.set_local_baseline(record)
