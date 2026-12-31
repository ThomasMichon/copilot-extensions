"""Private admission for an explicitly selected native coordinator invocation."""

from __future__ import annotations

import inspect
import os
import socket
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from zdd import routing
from zdd.conditional import RuntimeAttestation, RuntimePreparation
from zdd.diagnostics import process_start_time
from zdd.native_activation import NativeActivation
from zdd.native_passive import SelectedService
from zdd.native_passive_unit import NativePreparationError, linux_uid
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError, Refusal, read_frame, write_frame
from zdd.private_unix import UnixListener, connect

from . import __version__, config
from .coordinator_writer_stores import CoordinatorWriterStores
from .native_coordinator_handback import NativeCoordinatorBinding
from .native_coordinator_observation import answer_owner_observation, observe_owner
from .native_coordinator_transfer import NativeCoordinatorWriterTransfer, require_cutover_phase_locked
from .native_passive_start import _selected_target
from .queue_writer_epoch import QueueWriterAccess, QueueWriterEpoch
from .source_start import behavior_identity, config_identity

if TYPE_CHECKING:
    from .config import Config

_HOST = "127.0.0.1"
NativeCoordinatorRelease = Callable[[routing.Endpoint], None]


def runtime_identity(cfg: Config) -> str:
    """Bind the effective Dispatch configuration and behavior, not credentials."""
    return f"{config_identity(cfg)}:{behavior_identity(cfg)}"


def _endpoint_from_frame(value: object) -> routing.Endpoint:
    endpoint = routing.Endpoint.from_dict(value) if isinstance(value, dict) else None
    if (
        endpoint is None or not isinstance(value, dict) or endpoint.to_dict() != value
        or any(type(value.get(k)) is not int for k in ("port", "pid", "generation"))
    ):
        raise PrivateIPCError(Refusal.PROTOCOL)
    return endpoint


@dataclass(frozen=True)
class ActivatedCoordinatorSocket:
    socket: socket.socket
    routing_root: Path
    endpoint: routing.Endpoint
    writer_stores: CoordinatorWriterStores
    database_identities: tuple[tuple[int, int], ...]
    recovery_listener: UnixListener | None = field(default=None, repr=False)
    binding: NativeCoordinatorBinding = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "binding", NativeCoordinatorBinding(
            self.routing_root, self.endpoint, self.writer_stores, self.database_identities,
        ))

    @property
    def writer_epoch(self) -> QueueWriterAccess:
        return self.binding.stores.queue

    def owns_route(self) -> bool:
        return self.binding.owns_route()


@dataclass(frozen=True)
class NativeCoordinatorStart:
    """Receiver-owned checks for a trusted embedding, not a CLI start option.

    The adopter must confirm continuity in ``activation.observe`` and arrange
    a committed epoch for each database. This entry never transfers ownership.
    """

    activation: NativeActivation
    owner: PeerIdentity
    control_socket: Path
    writer_epoch: QueueWriterEpoch
    predecessor_writer_generation: int
    timeout: float = 60.0
    owner_observations: bool = False
    recovery_root: Path | None = None

    def _verify_selection(self) -> None:
        root, unit = _selected_target()
        routes = config.routing_dir()
        if routes.resolve(strict=True) != routes or self.activation.selected != SelectedService(
            root, routes, unit, __version__,
        ):
            raise NativePreparationError("native coordinator selection changed")

    def _verify_route(
        self, endpoint: routing.Endpoint, *, activating: bool, deadline: Deadline,
    ) -> str:
        root = self.activation.selected.routing_root
        old = self.activation.prepared.predecessor
        with routing.routing_lock(root, deadline=time.monotonic() + deadline.remaining()):
            return require_cutover_phase_locked(root, old, endpoint, self.owner, activating=activating)

    @contextmanager
    def socket_after_activation(self, cfg: Config) -> Iterator[ActivatedCoordinatorSocket]:
        """Reserve without listening; yield the *same* socket after owner release."""
        selected = self.activation.selected
        old = self.activation.prepared.predecessor
        epoch = self.writer_epoch
        database = Path(cfg.db_path).expanduser()
        if (
            type(self.timeout) not in (int, float) or not 0 < self.timeout <= 120
            or cfg.host != _HOST or not database.is_absolute()
            or database.resolve(strict=True) != database or epoch.database != database
            or type(self.predecessor_writer_generation) is not int
            or type(epoch.generation) is not int
            or not 0 < self.predecessor_writer_generation < epoch.generation
            or not self.control_socket.is_absolute()
            or self.control_socket.parent.resolve(strict=True) != self.control_socket.parent
            or self.recovery_root not in (None, selected.root)
        ):
            raise NativePreparationError("invalid native coordinator launch context")
        identity = runtime_identity(cfg)
        writers = CoordinatorWriterStores(epoch)
        identities = writers.identities()
        predecessor_writers = CoordinatorWriterStores(QueueWriterEpoch(database, self.predecessor_writer_generation))
        self._verify_selection()
        deadline = Deadline(self.timeout)
        birth = process_start_time(os.getpid())
        if birth is None:
            raise NativePreparationError("native coordinator process identity unavailable")
        candidate = routing.Endpoint(
            _HOST, self.activation.prepared.port, pid=os.getpid(), version=selected.generation,
            process_start_time=birth,
        )
        unit = self.activation.bind(old, candidate)
        with ExitStack() as stack:
            bound = stack.enter_context(closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)))
            bound.bind((_HOST, candidate.port))
            recovery = None
            if self.recovery_root is not None:
                from .native_recovery_service import bind_recovery_listener

                recovery = stack.enter_context(closing(bind_recovery_listener(self.recovery_root, candidate)))
            with closing(UnixListener(self.control_socket)) as listener:
                # The same pidfd-authenticated owner must prepare and release the candidate.
                with closing(listener.accept(deadline, expected=self.owner)) as channel:
                    authority = self.activation
                    if self.owner_observations:
                        authority = replace(authority, observe=lambda old, new, limit: observe_owner(
                            channel, deadline, old, new, limit,
                        ))
                    request = read_frame(channel, deadline)
                    binds_generations = "writer_generations" in request
                    proposed = request.pop("writer_generations", None)
                    expected = [self.predecessor_writer_generation, epoch.generation]
                    if (
                        request != _request("prepare", candidate)
                        or _endpoint_from_frame(request.get("endpoint")) != candidate
                        or (self.owner_observations and not binds_generations)
                        or (binds_generations and (
                            type(proposed) is not list or any(type(value) is not int for value in proposed)
                            or proposed != expected
                        ))
                    ):
                        raise PrivateIPCError(Refusal.PROTOCOL)
                    self._verify_route(candidate, activating=False, deadline=deadline)
                    authority.verify(old, candidate, unit, writer=old)
                    with predecessor_writers.checkout(identities):
                        started_at = self._verify_route(candidate, activating=False, deadline=deadline)
                    prepared: dict[str, object] = {"prepared": identity}
                    if binds_generations:
                        prepared["writer_generations"] = expected
                        prepared["attempt"] = started_at
                    write_frame(channel, prepared, deadline)
                    request = read_frame(channel, deadline)
                    active = _endpoint_from_frame(request.get("endpoint"))
                    if (
                        request != _request("activate", active)
                        or active.generation <= old.generation
                        or replace(active, generation=0) != candidate
                    ):
                        raise PrivateIPCError(Refusal.PROTOCOL)
                    self._verify_selection()
                    if self._verify_route(active, activating=True, deadline=deadline) != started_at:
                        raise NativePreparationError("native coordinator activation attempt changed")
                    authority.verify(old, active, unit, writer=active)
                    with writers.checkout(identities):
                        if self._verify_route(active, activating=True, deadline=deadline) != started_at:
                            raise NativePreparationError("native coordinator activation attempt changed")
                        self._verify_selection()
                        channel.check_peer(deadline)
                        write_frame(channel, {"activation": "admitted"}, deadline)
            yield ActivatedCoordinatorSocket(bound, selected.routing_root, active, writers, identities, recovery)


def _request(operation: str, endpoint: routing.Endpoint) -> dict[str, object]:
    return {"operation": operation, "endpoint": endpoint.to_dict()}


@contextmanager
def prepare_native_coordinator(
    path: Path, endpoint: routing.Endpoint, *, cfg: Config, timeout: float,
    attest_ready: Callable[[routing.Endpoint, float], RuntimeAttestation | None],
    writer_transfer: NativeCoordinatorWriterTransfer | None = None,
    owner_observations: bool = False,
) -> Iterator[tuple[RuntimePreparation, NativeCoordinatorRelease]]:
    """Prepare privately, then release only after the owner transfers writers."""
    if (
        endpoint.pid is None or endpoint.process_start_time is None
        or type(timeout) not in (int, float) or not 0 < timeout <= 120
    ):
        raise PrivateIPCError(Refusal.IDENTITY)
    if (
        not callable(attest_ready) or inspect.iscoroutinefunction(attest_ready)
        or inspect.iscoroutinefunction(getattr(attest_ready, "__call__", None))
        or (owner_observations and writer_transfer is None)
    ):
        raise PrivateIPCError(Refusal.AUTHORITY)
    identity = runtime_identity(cfg)
    peer = PeerIdentity(endpoint.pid, endpoint.process_start_time, str(linux_uid()))
    deadline = Deadline(timeout)
    with closing(connect(path, peer, deadline)) as channel:
        prepare_request = _request("prepare", endpoint)
        prepared: dict[str, object] = {"prepared": identity}
        if writer_transfer is not None:
            generations = [writer_transfer.predecessor_generation, writer_transfer.successor_generation]
            prepare_request["writer_generations"] = generations
            prepared["writer_generations"] = generations
        write_frame(channel, prepare_request, deadline)
        if owner_observations and writer_transfer is not None:
            answer_owner_observation(
                channel, deadline, writer_transfer.activation, endpoint,
                writer=writer_transfer.activation.prepared.predecessor,
            )
        report = read_frame(channel, deadline)
        transfer = None
        if writer_transfer is not None:
            attempt = report.pop("attempt", None)
            if not isinstance(attempt, str) or not attempt or report != prepared:
                raise PrivateIPCError(Refusal.AUTHORITY)
            transfer = writer_transfer.capture(
                Path(cfg.db_path).expanduser(), endpoint, deadline, prepared_attempt=attempt,
            )
        elif report != prepared:
            raise PrivateIPCError(Refusal.AUTHORITY)

        def release(active: routing.Endpoint) -> None:
            if transfer is not None:
                transfer.publish(active, deadline, verify_peer=lambda: channel.check_peer(deadline))
            write_frame(channel, _request("activate", active), deadline)
            if owner_observations and writer_transfer is not None:
                answer_owner_observation(channel, deadline, writer_transfer.activation, active, writer=active)
            if read_frame(channel, deadline) != {"activation": "admitted"}:
                raise PrivateIPCError(Refusal.AUTHORITY)
            while True:
                # The private admission reply is not serving readiness.
                report = attest_ready(active, deadline.remaining())
                if report is not None:
                    if (
                        type(report) is not RuntimeAttestation
                        or report.config_identity != identity or report.pid != peer.pid
                        or report.process_start_time != peer.start_time or report.version != endpoint.version
                        or process_start_time(peer.pid) != peer.start_time
                    ):
                        raise PrivateIPCError(Refusal.IDENTITY)
                    if report.ready is True:
                        deadline.remaining()
                        return
                time.sleep(min(0.05, deadline.remaining()))

        yield RuntimePreparation(endpoint.pid, endpoint.process_start_time, endpoint.version, identity, True), release
