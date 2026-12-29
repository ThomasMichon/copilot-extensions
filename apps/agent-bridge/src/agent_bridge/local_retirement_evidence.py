"""Publish a local retirement outcome to its original in-memory custodian."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from .session_host.host_record import HostRecord, _same_local_retirement, launch_identity
from .session_host.index_writer import LedgerJob, held_wait, run_index_job

log = logging.getLogger(__name__)

# A proven exit restricts the next launch admission until the index accepts its
# exact empty-slot registration; a rejected attempt does not discard the guard.
_empty_slot_guards: dict[str, object] = {}


def keep_empty_slot_guard(session_id: str) -> None:
    _empty_slot_guards.setdefault(session_id, object())


def empty_slot_guard(session_id: str) -> object | None:
    return _empty_slot_guards.get(session_id)


def settle_empty_slot_guard(session_id: str, captured: object | None) -> None:
    if captured is not None and _empty_slot_guards.get(session_id) is captured:
        del _empty_slot_guards[session_id]


@dataclass(frozen=True)
class LocalRetirementMembers:
    """Original observation pins, without conferring exact retirement authority."""

    nonce: str
    host: tuple[int, str | None]
    child: tuple[int, str | None]
    group: tuple[int, str | None] | None

    @classmethod
    def from_record(cls, record: Any) -> LocalRetirementMembers | None:
        if not isinstance(record, HostRecord) or record.boundary != "local" or not record.nonce:
            return None
        if record.host_pid <= 0 and record.child_pid <= 0:
            return None
        extra = record.extra or {}
        host, child = extra.get("host_process_start"), extra.get("child_process_start")
        host_pin = (record.host_pid, host if isinstance(host, str) and host else None)
        child_pin = (record.child_pid, child if isinstance(child, str) and child else None)
        group = host_pin if record.host_pid > 0 and extra.get("host_group_leader") is True else None
        return cls(record.nonce, host_pin, child_pin, group)

    async def retain(self, sid: str) -> bool:
        job = LedgerJob("incomplete-index", sid, (self.nonce, self.host, self.child, self.group))
        return (await run_index_job(job, f"Retained local retirement evidence for {sid}")) is not False


@dataclass(frozen=True)
class LocalRetirementIdentity:
    launch: tuple[object, ...]
    nonce: str
    owner_generation: str
    owner_pid: int
    hosted_transport: bool
    host: tuple[int, str]
    child: tuple[int, str]
    group: tuple[int, str] | None

    @classmethod
    def from_record(cls, record: Any) -> LocalRetirementIdentity | None:
        identity = launch_identity(record)
        if not isinstance(record, HostRecord) or identity is None or record.boundary != "local":
            return None
        extra = getattr(record, "extra", None) or {}
        host, child = extra.get("host_process_start"), extra.get("child_process_start")
        generation, owner = getattr(record, "owner_generation", ""), getattr(record, "owner_pid", 0)
        if not (
            record.nonce and generation and owner > 0 and record.host_pid > 0 and record.child_pid > 0
            and isinstance(host, str) and host and isinstance(child, str) and child
        ):
            return None
        if sys.platform != "win32" and extra.get("host_group_leader") is not True:
            return None
        group = (record.host_pid, host) if sys.platform != "win32" else None
        return cls(
            identity, record.nonce, generation, owner, bool(extra.get("hosted_transport")),
            (record.host_pid, host), (record.child_pid, child), group,
        )


@dataclass(frozen=True)
class LocalRetirementResult:
    """Positive pinned process/tree exit; durable settlement is independent."""

    identity: LocalRetirementIdentity
    settled: bool


async def observe_absent_retirement(manager: Any, sid: str, identity: LocalRetirementIdentity) -> LocalRetirementResult | None:
    """Only explicit retirement may settle the original from an absent index."""
    from . import hosted_cleanup_pending as ledger

    if manager._host_index is None or await manager._admitted_record_off_loop(sid) is not None:
        return None

    def observe() -> LocalRetirementResult | None:
        if not (ledger.exited(*identity.host) and ledger.exited(*identity.child)
                and (identity.group is None or ledger.group_gone(*identity.group))):
            return None
        return LocalRetirementResult(identity, settled=ledger.release(sid, identity.nonce))

    work, interrupted = await held_wait(observe)
    if interrupted:
        raise asyncio.CancelledError
    result = work.result()
    if result is None or not result.settled:
        return result
    if await manager._admitted_record_off_loop(sid) is not None:
        return LocalRetirementResult(identity, settled=False)
    return result


async def settle_observed_local_retirement(manager: Any, sid: str, holder: Any) -> None:
    from . import hosted_cleanup_pending as ledger
    from .hosted_transport_prepare import _UNSETTLED

    record, members = holder.record, holder.members
    if not isinstance(record, HostRecord) or members is None or members != LocalRetirementMembers.from_record(record):
        return
    expected = replace(record, extra=dict(record.extra))
    if manager._host_index is None:
        return
    current = await manager._admitted_record_off_loop(sid)
    if (
        (current is not None and (not _same_local_retirement(current, expected)
                                  or launch_identity(current) != launch_identity(expected)))
        or _UNSETTLED.get(sid) is not holder or await members.retain(sid)
    ):
        return
    work, interrupted = await held_wait(lambda: ledger.release(sid, members.nonce))
    if interrupted:
        raise asyncio.CancelledError
    if not work.result() or _UNSETTLED.get(sid) is not holder:
        return

    def finish() -> None:
        if (_UNSETTLED.get(sid) is holder and _same_local_retirement(holder.record, expected)
                and launch_identity(holder.record) == launch_identity(expected)):
            keep_empty_slot_guard(sid)
            holder.reaped = {"retired": True}

    await manager._fence_launch_off_loop(
        sid, expected if current is not None else None,
        retire=current is not None, confirmed_stop=current is not None,
        exact_local=current is not None, apply=finish,
    )


async def reap_and_publish(
    record: Any, reap: Callable[[], LocalRetirementResult | None],
) -> LocalRetirementResult | None:
    from .hosted_relaunch import LocalRetirement
    from .hosted_transport_prepare import _UNSETTLED
    from .session_host_launch_fence import LaunchFencePendingError

    sid = record.session_id
    holder = _UNSETTLED.get(sid)
    if not isinstance(holder, LocalRetirement):
        holder = None
    identity = holder.identity if holder is not None else None
    if holder is not None and holder.members is not None and (
        LocalRetirementMembers.from_record(record) != holder.members
        or LocalRetirementIdentity.from_record(record) != identity
        or (identity is None and holder.members.group is not None)
    ):
        try:
            await holder.members.retain(sid)
        except (OSError, ValueError, RuntimeError) as exc:
            raise LaunchFencePendingError(sid, "read") from exc
        raise LaunchFencePendingError(sid, "read")
    work, interrupted = await held_wait(reap)
    error = None if work.cancelled() else work.exception()
    result = getattr(error, "local_retirement", None) if error else None
    if error is None and not work.cancelled():
        result = work.result()
    if (
        isinstance(result, LocalRetirementResult) and result.identity == identity
        and holder is not None and _UNSETTLED.get(sid) is holder
    ):
        holder.accept_retirement(result)
    if interrupted:
        if error is not None:
            log.warning("Session Host reap for %s failed after cancellation: %s", sid, error)
        raise asyncio.CancelledError
    return work.result()
