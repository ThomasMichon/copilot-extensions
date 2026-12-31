"""Rebind a still-live native coordinator after owner-fenced writer handback."""

from __future__ import annotations

import os
import sys
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path

from zdd import breadcrumb, routing
from zdd.cutover_lock import lock_path
from zdd.diagnostics import process_start_time
from zdd.native_passive import _holds_cutover_lock
from zdd.native_passive_unit import NativePreparationError, linux_uid
from zdd.private_protocol import Deadline, deadline_lock
from zdd.private_unix import UnixChannel

from .coordinator_writer_stores import CoordinatorStoreAccess, CoordinatorWriterStores
from .native_writer_witness import NativeWriterWitness
from .queue_writer_epoch import QueueWriterEpoch, QueueWriterLease, WriterEpochRefused


@dataclass(frozen=True)
class HandbackPublication:
    attempt: str
    failed: routing.Endpoint
    restored: routing.Endpoint
    failed_writer_generation: int
    writer_generation: int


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
        steering, status = writers.side_epochs
        self.stores = CoordinatorStoreAccess(
            _BoundStore(writers.queue.database, self),
            _BoundStore(steering.database, self),
            _BoundStore(status.database, self),
        )

    def acquire(self, database: Path) -> QueueWriterLease:
        with self._guard:
            writers = self._writers
        for epoch in (writers.queue, *writers.side_epochs):
            if epoch.database == database:
                return epoch.acquire()
        raise WriterEpochRefused("database is not a bound coordinator store")

    def owns_route(self) -> bool:
        try:
            with self._guard:
                endpoint = self._endpoint
            table = routing.read_table(self._root, strict=True) or {}
            with self._guard:
                return self._endpoint == endpoint and table.get("active") == endpoint.to_dict()
        except (OSError, ValueError, RuntimeError):
            return False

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
