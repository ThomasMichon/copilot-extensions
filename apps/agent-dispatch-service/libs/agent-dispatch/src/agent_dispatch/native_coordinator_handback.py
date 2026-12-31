"""Rebind a still-live native coordinator after owner-fenced writer handback."""

from __future__ import annotations

import os
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from zdd import breadcrumb, routing
from zdd.cutover_lock import lock_path
from zdd.diagnostics import process_start_time
from zdd.native_passive import _holds_cutover_lock
from zdd.native_passive_unit import NativePreparationError, linux_uid
from zdd.private_protocol import Deadline, PrivateIPCError, Refusal, deadline_lock, read_frame, write_frame
from zdd.private_unix import UnixChannel

from .coordinator_writer_stores import CoordinatorStoreAccess, CoordinatorWriterStores
from .native_coordinator_transfer import require_cutover_phase_locked
from .native_writer_witness import NativeWriterWitness
from .queue_writer_epoch import QueueWriterEpoch, QueueWriterLease, WriterEpochRefused


@dataclass(frozen=True)
class HandbackPublication:
    attempt: str
    failed: routing.Endpoint
    restored: routing.Endpoint
    failed_writer_generation: int
    writer_generation: int

    def frame(self) -> dict[str, object]:
        return {
            "operation": "adopt-native-writer-return", "attempt": self.attempt,
            "failed": self.failed.to_dict(), "restored": self.restored.to_dict(),
            "failed_writer_generation": self.failed_writer_generation,
            "writer_generation": self.writer_generation,
        }

    @classmethod
    def read(cls, frame: dict[str, object]) -> HandbackPublication:
        attempt = frame.get("attempt")
        failed_gen, gen = frame.get("failed_writer_generation"), frame.get("writer_generation")
        failed_raw, restored_raw = frame.get("failed"), frame.get("restored")
        failed = routing.Endpoint.from_dict(failed_raw) if isinstance(failed_raw, dict) else None
        restored = routing.Endpoint.from_dict(restored_raw) if isinstance(restored_raw, dict) else None
        if (
            not isinstance(attempt, str) or not attempt or type(failed_gen) is not int or type(gen) is not int
            or failed is None or restored is None
        ):
            raise PrivateIPCError(Refusal.PROTOCOL)
        proposal = cls(attempt, failed, restored, failed_gen, gen)
        if proposal.frame() != frame:
            raise PrivateIPCError(Refusal.PROTOCOL)
        return proposal


@dataclass(frozen=True)
class NativeReturnFence:
    """Successor-authenticated closure of new admissions, not a drain receipt."""

    failed: routing.Endpoint
    writer_generation: int
    attempt: str
    admission_closed: bool
    _channel: UnixChannel = field(repr=False, compare=False)


def _fence_request(attempt: str, endpoint: routing.Endpoint, generation: int) -> dict[str, object]:
    return {
        "operation": "fence-native-writer-return", "attempt": attempt,
        "endpoint": endpoint.to_dict(), "writer_generation": generation,
    }


def read_native_return_fence(
    channel: UnixChannel, witness: NativeWriterWitness, deadline: Deadline,
) -> NativeReturnFence:
    """Request an exact one-attempt fence from the failed native process."""
    if sys.platform != "linux" or type(channel) is not UnixChannel:
        raise PrivateIPCError(Refusal.IDENTITY)
    peer, failed = channel.peer, witness.successor
    if (peer.pid, peer.start_time, peer.principal) != (
        failed.pid, failed.process_start_time, witness.owner.principal,
    ):
        raise PrivateIPCError(Refusal.IDENTITY)
    request = _fence_request(witness.attempt, failed, witness.successor_generation)
    write_frame(channel, request, deadline)
    report = read_frame(channel, deadline)
    if report.get("admission_closed") is not True or report != {**request, "admission_closed": True}:
        raise PrivateIPCError(Refusal.AUTHORITY)
    return NativeReturnFence(failed, witness.successor_generation, witness.attempt, True, channel)


def request_handback_adoption(channel: UnixChannel, proposal: HandbackPublication, deadline: Deadline) -> None:
    """Deliver only to the exact original native process, not its current route."""
    if sys.platform != "linux" or type(channel) is not UnixChannel:
        raise PrivateIPCError(Refusal.IDENTITY)
    if (channel.peer.pid, channel.peer.start_time) != (
        proposal.restored.pid, proposal.restored.process_start_time,
    ):
        raise PrivateIPCError(Refusal.IDENTITY)
    write_frame(channel, proposal.frame(), deadline)
    report = read_frame(channel, deadline)
    if report.get("adopted") is not True or report != {"adopted": True, **proposal.frame()}:
        raise PrivateIPCError(Refusal.AUTHORITY)


@dataclass(frozen=True)
class _BoundStore:
    database: Path
    receiver: NativeCoordinatorBinding

    def acquire(self) -> QueueWriterLease:
        return self.receiver.acquire(self.database)


class NativeCoordinatorBinding:
    """Keep live stores tied to one in-process route and writer generation."""

    def __init__(
        self, root: Path, endpoint: routing.Endpoint, writers: CoordinatorWriterStores,
        identities: tuple[tuple[int, int], ...],
    ) -> None:
        self._root = root
        self._endpoint = endpoint
        self._writers = writers
        self._identities = identities
        self._guard = threading.Lock()
        self._return_fence: NativeWriterWitness | None = None
        steering, status = writers.side_epochs
        self.stores = CoordinatorStoreAccess(
            _BoundStore(writers.queue.database, self),
            _BoundStore(steering.database, self),
            _BoundStore(status.database, self),
        )

    def acquire(self, database: Path) -> QueueWriterLease:
        with self._guard:
            if self._return_fence is not None:
                raise WriterEpochRefused("native coordinator writer admission is fenced for return")
            writers = self._writers
        for epoch in (writers.queue, *writers.side_epochs):
            if epoch.database == database:
                return epoch.acquire()
        raise WriterEpochRefused("database is not a bound coordinator store")

    def owns_route(self) -> bool:
        try:
            with self._guard:
                if self._return_fence is not None:
                    return False
                endpoint = self._endpoint
            table = routing.read_table(self._root, strict=True) or {}
            with self._guard:
                return (
                    self._return_fence is None and self._endpoint == endpoint
                    and table.get("active") == endpoint.to_dict()
                )
        except (OSError, ValueError, RuntimeError):
            return False

    def serve_return_fence(
        self, witness: NativeWriterWitness, *, owner_channel: UnixChannel, deadline: Deadline,
    ) -> None:
        """Close new writer admissions; the owner still waits for the epoch locks."""
        if sys.platform != "linux" or type(owner_channel) is not UnixChannel:
            raise NativePreparationError("native writer fence requires a Linux peer channel")
        self._return_fence_request(witness, read_frame(owner_channel, deadline), owner_channel, deadline)

    def _return_fence_request(
        self, witness: NativeWriterWitness, frame: dict[str, object], owner_channel: UnixChannel, deadline: Deadline,
    ) -> None:
        if sys.platform != "linux" or type(owner_channel) is not UnixChannel:
            raise NativePreparationError("native writer fence requires a Linux peer channel")
        owner_channel.check_peer(deadline)
        if owner_channel.peer != witness.owner or owner_channel.peer.principal != str(linux_uid()):
            raise PrivateIPCError(Refusal.IDENTITY)
        request = _fence_request(witness.attempt, witness.successor, witness.successor_generation)
        if frame != request or type(frame.get("writer_generation")) is not int:
            raise PrivateIPCError(Refusal.PROTOCOL)
        born = process_start_time(os.getpid())
        with routing.routing_lock(self._root, deadline=time.monotonic() + deadline.remaining()):
            with deadline_lock(self._guard, deadline):
                if (
                    (self._return_fence is not None and self._return_fence != witness)
                    or self._endpoint != witness.successor
                    or not born or self._endpoint.pid != os.getpid() or self._endpoint.process_start_time != born
                    or self._writers.queue.generation != witness.successor_generation
                    or self._identities != witness.identities
                    or require_cutover_phase_locked(
                        self._root, witness.old, witness.successor, witness.owner, activating=True,
                    ) != witness.attempt
                ):
                    raise NativePreparationError("native writer return fence does not match the serving successor")
                witness.require(self._root)
                owner_channel.check_peer(deadline)
                self._return_fence = witness
        write_frame(owner_channel, {**request, "admission_closed": True}, deadline)

    def accept_handback(
        self, handback: HandbackPublication, *, owner_channel: UnixChannel, deadline: Deadline,
    ) -> None:
        """Adopt a restored route without changing markers, processes or breadcrumbs."""
        if sys.platform != "linux" or type(owner_channel) is not UnixChannel:
            raise NativePreparationError("native handback requires a Linux peer channel")
        owner_channel.check_peer(deadline)
        owner = owner_channel.peer
        born = process_start_time(os.getpid())
        failed, restored = handback.failed, handback.restored
        with routing.routing_lock(self._root, deadline=time.monotonic() + deadline.remaining()):
            with deadline_lock(self._guard, deadline):
                old = self._endpoint
                table = routing.read_table(self._root, strict=True) or {}
                record = breadcrumb.read_breadcrumb(self._root) or {}
                if (
                    not born or old.pid != os.getpid() or old.process_start_time != born
                    or type(handback.failed_writer_generation) is not int
                    or type(handback.writer_generation) is not int
                    or not self._writers.queue.generation < handback.failed_writer_generation < handback.writer_generation
                    or not old.generation < failed.generation < restored.generation
                    or replace(restored, generation=old.generation) != old
                    or failed.pid is None or failed.pid == old.pid or failed.process_start_time is None
                    or table.get("active") != restored.to_dict()
                    or table.get("previous") != failed.to_dict()
                    or record.get("state") not in {"conditional-flipped", "conditional-draining"}
                    or not handback.attempt or record.get("started_at") != handback.attempt
                    or record.get("old") != old.to_dict()
                    or record.get("new_port") != failed.port or record.get("new_pid") != failed.pid
                    or record.get("new_process_start_time") != failed.process_start_time
                    or record.get("pid") != owner.pid or record.get("owner_process_start_time") != owner.start_time
                    or owner.principal != str(linux_uid())
                    or not _holds_cutover_lock(lock_path(self._root), owner.pid)
                ):
                    raise NativePreparationError("native handback custody or restored publication changed")
                NativeWriterWitness(
                    handback.attempt, old, failed, owner, self._writers.queue.generation,
                    handback.failed_writer_generation, self._identities,
                ).require(self._root)
                writers = CoordinatorWriterStores(QueueWriterEpoch(self._writers.queue.database, handback.writer_generation))
                with writers.checkout(self._identities):
                    owner_channel.check_peer(deadline)
                    self._writers, self._endpoint = writers, restored
                    self._return_fence = None

    def serve_handback_adoption(self, *, owner_channel: UnixChannel, deadline: Deadline) -> None:
        if sys.platform != "linux" or type(owner_channel) is not UnixChannel:
            raise NativePreparationError("native handback requires a Linux peer channel")
        proposal = HandbackPublication.read(read_frame(owner_channel, deadline))
        self.accept_handback(proposal, owner_channel=owner_channel, deadline=deadline)
        write_frame(owner_channel, {"adopted": True, **proposal.frame()}, deadline)

    def serve_recovery_request(self, *, owner_channel: UnixChannel, deadline: Deadline) -> None:
        """Serve the finite recovery protocol from an adopted native runtime."""
        if sys.platform != "linux" or type(owner_channel) is not UnixChannel:
            raise PrivateIPCError(Refusal.IDENTITY)
        owner_channel.check_peer(deadline)
        frame = read_frame(owner_channel, deadline)
        if frame.get("operation") == "fence-native-writer-return":
            attempt = frame.get("attempt")
            if not isinstance(attempt, str) or not attempt:
                raise PrivateIPCError(Refusal.PROTOCOL)
            self._return_fence_request(NativeWriterWitness.read(self._root, attempt), frame, owner_channel, deadline)
            return
        proposal = HandbackPublication.read(frame)
        self.accept_handback(proposal, owner_channel=owner_channel, deadline=deadline)
        write_frame(owner_channel, {"adopted": True, **proposal.frame()}, deadline)
