"""Return writer custody and routing for one live, owner-fenced native attempt."""

from __future__ import annotations

import os
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from zdd import routing
from zdd.diagnostics import process_start_time
from zdd.native_activation import NativeActivation
from zdd.native_passive_unit import NativePreparationError, NativeUnit
from zdd.private_protocol import Deadline
from zdd.private_unix import UnixChannel

from .coordinator_writer_stores import CoordinatorWriterStores
from .native_coordinator_handback import HandbackPublication, NativeReturnFence, request_handback_adoption
from .native_coordinator_transfer import require_cutover_phase_locked
from .native_writer_witness import NativeWriterWitness
from .queue_writer_epoch import QueueWriterEpoch, WriterEpochTransferUnconfirmed


@dataclass
class BoundCoordinatorRestore:
    root: Path
    activation: NativeActivation
    candidate_unit: NativeUnit
    witness: NativeWriterWitness
    database: Path
    _thread: threading.Thread = field(default_factory=threading.current_thread, init=False, repr=False)
    _publication_started: bool = field(default=False, init=False, repr=False)

    def restore(
        self, generation: int, *, returned_channel: UnixChannel, failed_channel: UnixChannel,
        fence: NativeReturnFence, deadline: Deadline,
    ) -> HandbackPublication:
        """Publish a fresh writer epoch and route, then obtain original receiver admission."""
        if self._publication_started:
            raise WriterEpochTransferUnconfirmed("native writer restoration needs owner reconciliation")
        witness = self.witness
        old, failed = witness.old, witness.successor
        owner = witness.owner
        if (
            sys.platform != "linux" or os.getpid() != owner.pid or process_start_time(owner.pid) != owner.start_time
            or threading.current_thread() is not self._thread
            or type(generation) is not int or not witness.successor_generation < generation < 10**19
            or self.activation.selected.routing_root != self.root
            or self.activation.prepared.predecessor != old
            or type(returned_channel) is not UnixChannel or type(failed_channel) is not UnixChannel
            or (returned_channel.peer.pid, returned_channel.peer.start_time, returned_channel.peer.principal)
            != (old.pid, old.process_start_time, owner.principal)
            or (failed_channel.peer.pid, failed_channel.peer.start_time, failed_channel.peer.principal)
            != (failed.pid, failed.process_start_time, owner.principal)
            or type(fence) is not NativeReturnFence or fence.failed != failed or fence.attempt != witness.attempt
            or type(fence.writer_generation) is not int or fence.writer_generation != witness.successor_generation
            or fence.admission_closed is not True or fence._channel is not failed_channel
        ):
            raise NativePreparationError("native writer restoration lacks the exact original ownership and successor fence")
        returned_channel.check_peer(deadline)
        failed_channel.check_peer(deadline)
        self.activation.verify(old, failed, self.candidate_unit, writer=failed)
        writers = CoordinatorWriterStores(QueueWriterEpoch(self.database, witness.successor_generation))

        with routing.routing_lock(self.root, deadline=time.monotonic() + deadline.remaining()):
            def recheck() -> None:
                if require_cutover_phase_locked(self.root, old, failed, owner, activating=True) != witness.attempt:
                    raise NativePreparationError("native writer restoration attempt changed")
                witness.require(self.root)
                returned_channel.check_peer(deadline)
                failed_channel.check_peer(deadline)

            recheck()

            def authorize_publication() -> None:
                recheck()
                self._publication_started = True

            writers.transfer_to(witness.identities, generation=generation, before_publication=authorize_publication)
            returned_writers = CoordinatorWriterStores(QueueWriterEpoch(self.database, generation))
            with returned_writers.checkout(witness.identities):
                recheck()
                restored, previous = routing._publish_active_unlocked(
                    self.root, bind=old.bind, port=old.port, pid=old.pid, version=old.version,
                    process_start_time=old.process_start_time, demote_existing=True,
                )
                if previous != failed or replace(restored, generation=old.generation) != old:
                    raise NativePreparationError("native handback publication was not confirmed")
        proposal = HandbackPublication(witness.attempt, failed, restored, witness.successor_generation, generation)
        request_handback_adoption(returned_channel, proposal, deadline)
        routing.validate_active(self.root, restored, lock_deadline=time.monotonic() + deadline.remaining())
        return proposal
