"""Transfer enrolled Dispatch writers under the exact private cutover owner."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from zdd import breadcrumb, routing
from zdd.cutover_lock import lock_path
from zdd.diagnostics import process_start_time
from zdd.native_activation import NativeActivation
from zdd.native_passive import _holds_cutover_lock
from zdd.native_passive_unit import NativePreparationError, NativeUnit, linux_uid
from zdd.private_protocol import Deadline, PeerIdentity

from .coordinator_writer_stores import CoordinatorWriterStores
from .native_writer_witness import NativeWriterWitness
from .queue_writer_epoch import QueueWriterEpoch, WriterEpochTransferUnconfirmed


def require_cutover_phase_locked(
    root: Path, old: routing.Endpoint, endpoint: routing.Endpoint, owner: PeerIdentity,
    *, activating: bool,
) -> str:
    """Inspect the exact routed pair and its original live lock holder."""
    table = routing.read_table(root, strict=True) or {}
    record = breadcrumb.read_breadcrumb(root) or {}
    started_at = record.get("started_at")
    if (
        not isinstance(started_at, str) or not started_at
        or record.get("state") != ("conditional-flipped" if activating else "conditional-started")
        or record.get("pid") != owner.pid
        or record.get("owner_process_start_time") != owner.start_time
        or record.get("old") != old.to_dict()
        or record.get("new_port") != endpoint.port
        or record.get("new_pid") != endpoint.pid
        or record.get("new_process_start_time") != endpoint.process_start_time
        or table.get("active") != (endpoint if activating else old).to_dict()
        or (activating and table.get("previous") != old.to_dict())
        or not _holds_cutover_lock(lock_path(root), owner.pid)
        or process_start_time(owner.pid) != owner.start_time
        or old.pid is None or old.process_start_time is None
        or process_start_time(old.pid) != old.process_start_time
    ):
        raise NativePreparationError("native coordinator route or cutover custody changed")
    return started_at


@dataclass(frozen=True)
class NativeCoordinatorWriterTransfer:
    activation: NativeActivation
    predecessor_generation: int
    successor_generation: int

    def capture(
        self, database: Path, candidate: routing.Endpoint, deadline: Deadline, *, prepared_attempt: str,
    ) -> BoundCoordinatorTransfer:
        before, after = self.predecessor_generation, self.successor_generation
        if type(before) is not int or type(after) is not int or not 1 <= before < after < 10**19:
            raise NativePreparationError("native writer transfer requires an advancing generation")
        birth = process_start_time(os.getpid())
        if birth is None:
            raise NativePreparationError("native writer transfer owner is unavailable")
        owner = PeerIdentity(os.getpid(), birth, str(linux_uid()))
        root = self.activation.selected.routing_root
        old = self.activation.prepared.predecessor
        unit = self.activation.bind(old, candidate)
        writers = CoordinatorWriterStores(QueueWriterEpoch(database, before))
        identities = writers.identities()
        with routing.routing_lock(root, deadline=time.monotonic() + deadline.remaining()):
            started_at = require_cutover_phase_locked(root, old, candidate, owner, activating=False)
            if started_at != prepared_attempt:
                raise NativePreparationError("native writer transfer preparation attempt changed")
            with writers.checkout(identities):
                deadline.remaining()
        return BoundCoordinatorTransfer(self, writers, identities, owner, candidate, unit, started_at)


@dataclass
class BoundCoordinatorTransfer:
    request: NativeCoordinatorWriterTransfer
    writers: CoordinatorWriterStores
    identities: tuple[tuple[int, int], ...]
    owner: PeerIdentity
    candidate: routing.Endpoint
    unit: NativeUnit
    started_at: str
    _thread: threading.Thread = field(default_factory=threading.current_thread, init=False, repr=False)
    _publication_started: bool = field(default=False, init=False, repr=False)

    def publish(
        self, active: routing.Endpoint, deadline: Deadline, *, verify_peer: Callable[[], None],
    ) -> None:
        if self._publication_started:
            raise WriterEpochTransferUnconfirmed("native writer transfer needs owner reconciliation")
        activation = self.request.activation
        root = activation.selected.routing_root
        old = activation.prepared.predecessor
        if (
            os.getpid() != self.owner.pid or threading.current_thread() is not self._thread
            or active.generation <= old.generation or replace(active, generation=0) != self.candidate
        ):
            raise NativePreparationError("native writer transfer does not match the captured owner and publication")
        verify_peer()
        activation.verify(old, active, self.unit, writer=old)
        with routing.routing_lock(root, deadline=time.monotonic() + deadline.remaining()):
            def recheck_attempt() -> None:
                if require_cutover_phase_locked(root, old, active, self.owner, activating=True) != self.started_at:
                    raise NativePreparationError("native writer transfer attempt changed")

            recheck_attempt()

            def authorize_publication() -> None:
                recheck_attempt()
                verify_peer()
                deadline.remaining()
                self._publication_started = True
                NativeWriterWitness(
                    self.started_at, old, active, self.owner, self.request.predecessor_generation,
                    self.request.successor_generation, self.identities,
                ).publish(root)

            self.writers.transfer_to(
                self.identities, generation=self.request.successor_generation,
                before_publication=authorize_publication,
            )
