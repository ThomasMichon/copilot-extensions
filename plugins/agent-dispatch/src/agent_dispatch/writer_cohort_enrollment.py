"""First-enrollment gate for an explicitly fenced, positively identified writer cohort."""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from zdd import routing
from zdd.cutover_lock import CutoverLock, lock_path
from zdd.diagnostics import process_start_time
from zdd.native_passive import _holds_cutover_lock, _private_directory, _write_new
from zdd.native_passive_unit import linux_uid
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError, Refusal, read_frame, write_frame
from zdd.private_unix import UnixChannel

from .coordinator_writer_stores import CoordinatorWriterStores
from .legacy_writer_admission import FirstEnrollmentAdmission
from .queue_writer_epoch import WriterEpochRefused, enroll_writer_epochs


@dataclass(frozen=True)
class CohortWriterFence:
    participant: PeerIdentity
    attempt: str
    identities: tuple[tuple[int, int], ...]
    _channel: UnixChannel = field(repr=False, compare=False)


def _request(attempt: str, identities: tuple[tuple[int, int], ...]) -> dict[str, object]:
    return {
        "operation": "fence-first-writer-enrollment",
        "attempt": attempt,
        "database_identities": [list(identity) for identity in identities],
    }


def serve_cohort_fence(
    channel: UnixChannel, *, owner: PeerIdentity, root: Path, attempt: str,
    identities: tuple[tuple[int, int], ...], admission: FirstEnrollmentAdmission,
    close_owned_handles: Callable[[], None], deadline: Deadline,
) -> None:
    """A cooperating process closes its own handles; no PID-based external close."""
    if sys.platform != "linux" or type(channel) is not UnixChannel or channel.peer != owner:
        raise PrivateIPCError(Refusal.IDENTITY)
    if owner.principal != str(linux_uid()):
        raise PrivateIPCError(Refusal.PRINCIPAL)
    request = _request(attempt, identities)
    if read_frame(channel, deadline) != request:
        raise PrivateIPCError(Refusal.PROTOCOL)
    # Match the live cutover owner without acquiring its already-held lease.
    if not _holds_cutover_lock(lock_path(root), owner.pid):
        raise PrivateIPCError(Refusal.AUTHORITY)
    channel.check_peer(deadline)
    admission.close_admission(attempt, deadline, close_owned_handles)
    channel.check_peer(deadline)
    write_frame(channel, {**request, "admission_closed": True, "handles_closed": True}, deadline)


def request_cohort_fence(
    channel: UnixChannel, participant: PeerIdentity, attempt: str,
    identities: tuple[tuple[int, int], ...], deadline: Deadline,
) -> CohortWriterFence:
    """Accept only a cooperative participant's attestation on its exact live channel."""
    if sys.platform != "linux" or type(channel) is not UnixChannel or channel.peer != participant:
        raise PrivateIPCError(Refusal.IDENTITY)
    request = _request(attempt, identities)
    write_frame(channel, request, deadline)
    reply = read_frame(channel, deadline)
    if (
        reply.get("admission_closed") is not True or reply.get("handles_closed") is not True
        or reply != {**request, "admission_closed": True, "handles_closed": True}
    ):
        raise PrivateIPCError(Refusal.AUTHORITY)
    return CohortWriterFence(participant, attempt, identities, channel)


@dataclass(frozen=True)
class ClosedWriterCohort:
    """Owner-observed closure; a best-effort descriptor scan is not this evidence."""

    identities: tuple[tuple[int, int], ...]
    participants: frozenset[PeerIdentity]
    writable_holders: tuple[PeerIdentity, ...]
    inventory_complete: bool
    replacement_admission_closed: bool


def enroll_dispatch_cohort(
    root: Path, route: routing.Endpoint, writers: CoordinatorWriterStores,
    *, attempt: str, expected: frozenset[PeerIdentity], fences: tuple[CohortWriterFence, ...],
    guard: CutoverLock, observe: Callable[[float], ClosedWriterCohort], deadline: Deadline,
) -> None:
    """Enroll only after all known writers and their replacement admission are fenced."""
    route_pid, route_birth = route.pid, route.process_start_time
    if (
        sys.platform != "linux" or guard.path != lock_path(root)
        or not attempt or len(attempt) > 64 or not attempt.isascii()
        or not all(c.isalnum() or c in "-_" for c in attempt)
        or not expected or len(fences) != len(expected)
        or {fence.participant for fence in fences} != expected
        or route_pid is None or route_birth is None
        or route.generation != writers.queue.generation
        or not any(
            (participant.pid, participant.start_time) == (route_pid, route_birth)
            for participant in expected
        )
    ):
        raise WriterEpochRefused("first enrollment needs an exact writer cohort, route and native lock")
    guard.require_owned()
    _private_directory(root, private=False)
    identities = writers.identities()
    databases = (writers.queue.database, *(epoch.database for epoch in writers.side_epochs))
    with routing.routing_lock(root, deadline=time.monotonic() + deadline.remaining()):
        def verify() -> None:
            guard.require_owned()
            table = routing.read_table(root, strict=True) or {}
            if table.get("active") != route.to_dict() or process_start_time(route_pid) != route_birth:
                raise WriterEpochRefused("first enrollment serving route changed")
            for fence in fences:
                if (
                    type(fence) is not CohortWriterFence or fence.attempt != attempt
                    or fence.identities != identities or fence.participant.principal != str(linux_uid())
                    or type(fence._channel) is not UnixChannel or fence._channel.peer != fence.participant
                ):
                    raise WriterEpochRefused("first enrollment participant fence is unconfirmed")
                fence._channel.check_peer(deadline)
            report = observe(deadline.remaining())
            if (
                type(report) is not ClosedWriterCohort or report.identities != identities
                or report.participants != expected or report.writable_holders != ()
                or report.inventory_complete is not True or report.replacement_admission_closed is not True
            ):
                raise WriterEpochRefused("first enrollment writer exclusion is unconfirmed")
            for fence in fences:
                fence._channel.check_peer(deadline)
            deadline.remaining()

        def authorize_enrollment() -> None:
            verify()
            try:
                _write_new(root / f".dispatch-writer-enrollment-{attempt}.json", {
                    "schema": 1, "attempt": attempt, "route": route.to_dict(), "owner_pid": os.getpid(),
                    "generation": writers.queue.generation, "identities": [list(identity) for identity in identities],
                    "participants": [
                        {"pid": peer.pid, "birth": peer.start_time}
                        for peer in sorted(expected, key=lambda source: (source.pid, source.start_time))
                    ],
                })
            except OSError:
                raise WriterEpochRefused("first enrollment witness is unavailable or already retained") from None

        enroll_writer_epochs(
            tuple(zip(databases, identities, strict=True)), generation=writers.queue.generation, attempt=attempt,
            authorize_enrollment=authorize_enrollment,
        )
