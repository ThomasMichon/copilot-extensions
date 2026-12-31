"""Verify an opt-in native writer transfer at the existing cutover boundaries."""

from __future__ import annotations

import inspect
import math
import socket
import sys
from collections.abc import Callable
from dataclasses import dataclass, field

from . import process_exit
from .native_passive import Preparation, ReadUnit, SelectedService, preparation_pending
from .native_passive_unit import NativePreparationError, NativeUnit
from .private_protocol import PeerIdentity
from .routing import Endpoint


@dataclass(frozen=True)
class NativeContinuity:
    """Receiver-observed writers and continuity for the exact endpoint pair."""

    predecessor: Endpoint
    successor: Endpoint
    writers: tuple[PeerIdentity, ...]
    preserved: bool


@dataclass(frozen=True)
class NativeActivation:
    """Owner-provided reads; the owner still executes the guarded writer transfer."""

    selected: SelectedService
    prepared: Preparation
    read_unit: ReadUnit = field(repr=False)
    observe: Callable[[Endpoint, Endpoint, float], NativeContinuity] = field(repr=False)
    timeout: float = 3.0

    def __post_init__(self) -> None:
        if type(self.timeout) not in (int, float) or not math.isfinite(self.timeout) or not 0 < self.timeout <= 3:
            raise ValueError("native activation observation requires a bounded timeout")
        for read in (self.read_unit, self.observe):
            if not callable(read) or inspect.iscoroutinefunction(read) or inspect.iscoroutinefunction(getattr(read, "__call__", None)):
                raise ValueError("native activation observations must be synchronous and callable")

    def verify_prepared(self, predecessor: Endpoint, port: int, version: str | None) -> None:
        prepared = self.prepared
        if (
            sys.platform != "linux" or prepared.predecessor != predecessor or prepared.selection != self.selected
            or prepared.unit != self.selected.unit or prepared.port != port
            or version != self.selected.generation
            or preparation_pending(self.selected.root)
            or not process_exit.observe_original_exit(prepared.candidate.pid, prepared.candidate.start_time)
        ):
            raise NativePreparationError("native activation needs the exact settled preparation")

    def available_port(self) -> int:
        port = self.prepared.port
        if type(port) is not int or not 0 < port < 65536 or port == self.prepared.predecessor.port:
            raise NativePreparationError("native activation has no distinct prepared port")
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind(("127.0.0.1", port))
        except OSError:
            raise NativePreparationError("native activation prepared port is unavailable") from None
        return port

    def bind(self, predecessor: Endpoint, successor: Endpoint) -> NativeUnit:
        """A finite, released standby must not itself become the serving invocation."""
        self.verify_prepared(predecessor, successor.port, successor.version)
        if successor.bind != "127.0.0.1":
            raise NativePreparationError("native activation does not match the prepared loopback address")
        observed = self.read_unit(self.selected.unit, self.timeout)
        self.selected.verify_unit(observed)
        peer = observed.peer()
        if (
            observed.invocation == self.prepared.invocation or peer == self.prepared.candidate
            or peer.pid != successor.pid or peer.start_time != successor.process_start_time
        ):
            raise NativePreparationError("native activation requires a different exact selected invocation")
        return observed

    def verify(
        self, predecessor: Endpoint, successor: Endpoint, candidate: NativeUnit,
        *, writer: Endpoint,
    ) -> None:
        if self.bind(predecessor, successor) != candidate:
            raise NativePreparationError("selected native successor changed")
        self.verify_writers(predecessor, successor, writer=writer)

    def verify_writers(self, predecessor: Endpoint, successor: Endpoint, *, writer: Endpoint) -> None:
        record = self.observe(predecessor, successor, self.timeout)
        if (
            type(record) is not NativeContinuity or record.predecessor != predecessor
            or record.successor != successor or record.preserved is not True
            or type(record.writers) is not tuple or len(record.writers) != 1
            or type(record.writers[0]) is not PeerIdentity
            or (record.writers[0].pid, record.writers[0].start_time) != (writer.pid, writer.process_start_time)
        ):
            raise NativePreparationError("native activation writer or continuity evidence is unconfirmed")
