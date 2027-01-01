"""Opt-in serving launch for a selected native coordinator, never a fallback."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from zdd import routing
from zdd.conditional import RuntimeAttestation, RuntimePreparation
from zdd.cutover_lock import CutoverLock, lock_path
from zdd.diagnostics import process_start_time
from zdd.native_activation import NativeActivation, NativeContinuity
from zdd.native_passive import (
    Preparation, SelectedService, _holds_cutover_lock, _private_directory, _read_private,
    _write_new, preparation_pending,
)
from zdd.native_passive_stage import sync_directory
from zdd.native_passive_unit import REFUSED_EXIT, NativePreparationError, linux_uid, read_native_unit
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError

from . import __version__, config
from .coordinator_writer_stores import CoordinatorWriterStores
from .native_coordinator_start import (
    NativeCoordinatorRelease, NativeCoordinatorStart, prepare_native_coordinator, runtime_identity,
)
from .native_coordinator_transfer import NativeCoordinatorWriterTransfer
from .native_passive_start import NATIVE_SERVE_STAGE, _selected_target
from .queue_writer_epoch import QueueWriterEpoch, WriterEpochRefused, WriterEpochTransferUnconfirmed
from .writer_cohort_enrollment import ClosedWriterCohort, CohortWriterFence, enroll_dispatch_cohort

if TYPE_CHECKING:
    from .config import Config


def _boot_id() -> str:
    boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    if re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", boot) is None:
        raise NativePreparationError("native serving launch boot identity is unavailable")
    return boot


def serving_launch_pending(root: Path) -> bool:
    try:
        (root / NATIVE_SERVE_STAGE).lstat()
    except FileNotFoundError:
        return False
    return True


def _wire_peer(peer: PeerIdentity) -> dict[str, object]:
    return {"pid": peer.pid, "birth": peer.start_time}


def _peer(value: object) -> PeerIdentity:
    if not isinstance(value, dict) or set(value) != {"pid", "birth"}:
        raise NativePreparationError("native serving launch has an invalid peer")
    pid, birth = value["pid"], value["birth"]
    if type(pid) is not int or not isinstance(birth, str):
        raise NativePreparationError("native serving launch has an invalid peer")
    return PeerIdentity(pid, birth, str(linux_uid()))


@dataclass(frozen=True)
class NativeServingLaunch:
    selected: SelectedService
    preparation: Preparation
    owner: PeerIdentity
    predecessor_generation: int
    successor_generation: int
    config_identity: str
    boot_id: str
    expires: float

    @property
    def stage(self) -> Path:
        return self.selected.root / NATIVE_SERVE_STAGE

    @property
    def control_socket(self) -> Path:
        return self.stage / "control.sock"

    def _wire(self) -> dict[str, object]:
        p = self.preparation
        return {
            "schema": 1, "unit": self.selected.unit, "slot": self.selected.generation,
            "routing_root": str(self.selected.routing_root), "incumbent": p.predecessor.to_dict(),
            "standby": _wire_peer(p.candidate), "request": p.id, "invocation": p.invocation,
            "inode": p.inode, "port": p.port, "owner": _wire_peer(self.owner),
            "predecessor_generation": self.predecessor_generation,
            "successor_generation": self.successor_generation,
            "config_identity": self.config_identity, "boot_id": self.boot_id, "expires": self.expires,
        }

    def remaining(self) -> float:
        left = self.expires - time.monotonic()
        if not 0 < left <= 120:
            raise NativePreparationError("native serving launch expired or has an invalid budget")
        return left

    def require_owner(self) -> None:
        self.remaining()
        root = self.selected.routing_root
        table = routing.read_table(root, strict=True) or {}
        if (
            table.get("active") != self.preparation.predecessor.to_dict()
            or self.boot_id != _boot_id()
            or process_start_time(self.owner.pid) != self.owner.start_time
            or not _holds_cutover_lock(lock_path(root), self.owner.pid)
        ):
            raise NativePreparationError("native serving launch has no current cutover owner or incumbent")

    @contextmanager
    def prepare_controller(
        self, endpoint: routing.Endpoint, *, transfer: NativeCoordinatorWriterTransfer, cfg: Config,
        attest_ready: Callable[[routing.Endpoint, float], RuntimeAttestation | None],
    ) -> Iterator[tuple[RuntimePreparation, NativeCoordinatorRelease]]:
        """Bind the owner-side controller to this staged, selected unit invocation."""
        if (
            os.getpid() != self.owner.pid or transfer.activation.selected != self.selected
            or transfer.activation.prepared != self.preparation
            or transfer.predecessor_generation != self.predecessor_generation
            or transfer.successor_generation != self.successor_generation
            or runtime_identity(cfg) != self.config_identity
            or NativeServingLaunch.read(self.selected) != self
        ):
            raise NativePreparationError("native serving controller does not match the retained launch")
        with prepare_native_coordinator(
            self.control_socket, endpoint, cfg=cfg, timeout=self.remaining(), attest_ready=attest_ready,
            writer_transfer=transfer, owner_observations=True,
        ) as controller:
            yield controller

    def retire_admitted(
        self, endpoint: routing.Endpoint, *, transfer: NativeCoordinatorWriterTransfer,
        attest_ready: Callable[[routing.Endpoint, float], RuntimeAttestation | None],
    ) -> None:
        """Remove only this launch once the owner has independently attested serving."""
        selected = self.selected
        if (
            os.getpid() != self.owner.pid or self.boot_id != _boot_id()
            or process_start_time(self.owner.pid) != self.owner.start_time
            or transfer.activation.selected != selected or transfer.activation.prepared != self.preparation
            or endpoint.generation <= self.preparation.predecessor.generation
        ):
            raise NativePreparationError("retiring native serving launch requires its exact owner and candidate")
        transfer.activation.bind(self.preparation.predecessor, endpoint)
        report = attest_ready(endpoint, self.remaining())
        if (
            type(report) is not RuntimeAttestation or report.ready is not True
            or report.pid != endpoint.pid or report.process_start_time != endpoint.process_start_time
            or report.version != endpoint.version or report.config_identity != self.config_identity
        ):
            raise NativePreparationError("native serving launch is not attested ready for retirement")
        with routing.routing_lock(selected.routing_root, deadline=time.monotonic() + self.remaining()):
            table = routing.read_table(selected.routing_root, strict=True) or {}
            _private_directory(self.stage, private=True)
            path = self.stage / "intent.json"
            if (
                table.get("active") != endpoint.to_dict()
                or table.get("previous") != self.preparation.predecessor.to_dict()
                or not _holds_cutover_lock(lock_path(selected.routing_root), self.owner.pid)
                or _read_private(path) != self._wire()
                or {item.name for item in self.stage.iterdir()} != {path.name}
            ):
                raise NativePreparationError("native serving launch changed or still has controls attached")
            path.unlink()
            self.stage.rmdir()
            sync_directory(selected.root)

    @classmethod
    def read(cls, selected: SelectedService) -> NativeServingLaunch:
        stage = selected.root / NATIVE_SERVE_STAGE
        _private_directory(selected.root, private=False)
        _private_directory(stage, private=True)
        data = _read_private(stage / "intent.json")
        if not isinstance(data, dict):
            raise NativePreparationError("native serving launch intent is invalid")
        raw = data.get("incumbent")
        incumbent = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
        request, invocation, identity = (data.get(key) for key in ("request", "invocation", "config_identity"))
        boot = data.get("boot_id")
        inode, port, before, after, expiry = (
            data.get(key) for key in ("inode", "port", "predecessor_generation", "successor_generation", "expires")
        )
        if (
            incumbent is None or incumbent.bind != "127.0.0.1" or incumbent.pid is None
            or incumbent.process_start_time is None or incumbent.generation <= 0
            or not isinstance(request, str) or re.fullmatch(r"[a-f0-9]{32}", request) is None
            or not isinstance(invocation, str) or re.fullmatch(r"[a-f0-9]{32}", invocation) is None
            or not isinstance(identity, str) or re.fullmatch(r"[a-f0-9]{64}:[a-f0-9]{64}", identity) is None
            or not isinstance(boot, str) or boot != _boot_id()
            or type(inode) is not int or inode <= 0 or type(port) is not int or not 0 < port < 65536
            or port == incumbent.port or type(before) is not int or type(after) is not int
            or not 0 < before < after < 10**19 or isinstance(expiry, bool) or not isinstance(expiry, (int, float))
            or type(data.get("schema")) is not int
        ):
            raise NativePreparationError("native serving launch intent is invalid")
        preparation = Preparation(
            request, incumbent, port, _peer(data.get("standby")), selected.unit, invocation, inode, selected,
        )
        launch = cls(selected, preparation, _peer(data.get("owner")), before, after, identity, boot, expiry)
        if launch._wire() != data:
            raise NativePreparationError("native serving launch intent differs from the selected slot")
        launch.require_owner()
        return launch


@dataclass(frozen=True)
class NativeFirstWriterEnrollment:
    guard: CutoverLock
    attempt: str
    expected: frozenset[PeerIdentity]
    fences: tuple[CohortWriterFence, ...]
    observe: Callable[[float], ClosedWriterCohort]


def _capture_native_serving(
    transfer: NativeCoordinatorWriterTransfer, cfg: Config, *, timeout: float,
) -> NativeServingLaunch:
    selected, prepared = transfer.activation.selected, transfer.activation.prepared
    before, after = transfer.predecessor_generation, transfer.successor_generation
    if (
        type(timeout) not in (int, float) or not 0 < timeout <= 120
        or type(before) is not int or type(after) is not int or not 0 < before < after < 10**19
        or cfg.host != "127.0.0.1"
    ):
        raise NativePreparationError("native serving launch requires bounded advancing custody")
    birth = process_start_time(os.getpid())
    if not birth:
        raise NativePreparationError("native serving launch owner identity is unavailable")
    owner = PeerIdentity(os.getpid(), birth, str(linux_uid()))
    transfer.activation.verify_prepared(prepared.predecessor, prepared.port, selected.generation)
    return NativeServingLaunch(
        selected, prepared, owner, before, after, runtime_identity(cfg), _boot_id(), time.monotonic() + timeout,
    )


def _require_armable(launch: NativeServingLaunch) -> None:
    root = launch.selected.root
    _private_directory(root, private=False)
    launch.require_owner()
    if serving_launch_pending(root) or preparation_pending(root):
        raise NativePreparationError("native serving launch stage is unavailable or already retained")


def _publish_native_serving(
    launch: NativeServingLaunch, writers: CoordinatorWriterStores, identities: tuple[tuple[int, int], ...],
) -> None:
    selected = launch.selected
    with routing.routing_lock(selected.routing_root, deadline=time.monotonic() + launch.remaining()):
        _require_armable(launch)
        with writers.checkout(identities):
            launch.require_owner()
            try:
                launch.stage.mkdir(mode=0o700)
                _write_new(launch.stage / "intent.json", launch._wire())
                sync_directory(selected.root)
            except OSError:
                raise NativePreparationError("native serving launch stage is unavailable or already retained") from None


def arm_native_serving(
    transfer: NativeCoordinatorWriterTransfer, cfg: Config, *, timeout: float,
) -> NativeServingLaunch:
    """Stage a launch with existing writer custody; never enroll as a fallback."""
    launch = _capture_native_serving(transfer, cfg, timeout=timeout)
    writers = CoordinatorWriterStores(QueueWriterEpoch(Path(cfg.db_path).expanduser(), launch.predecessor_generation))
    _publish_native_serving(launch, writers, writers.identities())
    return launch


def arm_native_serving_after_enrollment(
    transfer: NativeCoordinatorWriterTransfer, cfg: Config, *, enrollment: NativeFirstWriterEnrollment, timeout: float,
) -> NativeServingLaunch:
    """Compose the owner's positive first enrollment and the existing packaged activation."""
    launch = _capture_native_serving(transfer, cfg, timeout=timeout)
    root, old = launch.selected.routing_root, launch.preparation.predecessor
    writers = CoordinatorWriterStores(QueueWriterEpoch(Path(cfg.db_path).expanduser(), launch.predecessor_generation))
    identities = writers.identities()

    def observe(remaining: float) -> ClosedWriterCohort:
        _require_armable(launch)
        observation = enrollment.observe(min(remaining, launch.remaining()))
        _require_armable(launch)
        if type(observation) is ClosedWriterCohort and observation.identities != identities:
            raise WriterEpochRefused("native serving launch database set changed before enrollment")
        return observation

    enroll_dispatch_cohort(
        root, old, writers, attempt=enrollment.attempt, expected=enrollment.expected, fences=enrollment.fences,
        guard=enrollment.guard, observe=observe, deadline=Deadline(launch.remaining()),
    )
    try:
        _publish_native_serving(launch, writers, identities)
    except (OSError, PrivateIPCError, RuntimeError, ValueError, WriterEpochRefused):
        raise WriterEpochTransferUnconfirmed("writer enrollment committed; native launch stage needs reconciliation") from None
    return launch


def _unbound_observation(_old: routing.Endpoint, _new: routing.Endpoint, _timeout: float) -> NativeContinuity:
    raise NativePreparationError("native serving launch has not authenticated its observer")


def serve_native_request(cfg: Config) -> None:
    """Enter the same native serving path from the packaged service command."""
    from .server import serve

    root, unit = _selected_target()
    selected = SelectedService(root, config.routing_dir().resolve(strict=True), unit, __version__)
    launch = NativeServingLaunch.read(selected)
    if runtime_identity(cfg) != launch.config_identity:
        raise NativePreparationError("native serving launch effective configuration changed")
    activation = NativeActivation(selected, launch.preparation, read_native_unit, _unbound_observation)
    database = Path(cfg.db_path).expanduser()
    serve(cfg, native_start=NativeCoordinatorStart(
        activation, launch.owner, launch.control_socket, QueueWriterEpoch(database, launch.successor_generation),
        launch.predecessor_generation, timeout=launch.remaining(), owner_observations=True, recovery_root=selected.root,
    ))


def run_requested_serving(root: Path, *, conflicting_options: bool) -> bool:
    """The ordinary service entrypoint may run an owned launch, never downgrade it."""
    try:
        if conflicting_options or preparation_pending(root):
            raise NativePreparationError("native serving launch conflicts with ordinary or finite startup")
        from .server import _default_config

        serve_native_request(_default_config())
        return True
    except NativePreparationError as error:
        print(json.dumps(error.report()), file=sys.stderr)
        raise SystemExit(REFUSED_EXIT) from None
    except (OSError, PrivateIPCError, RuntimeError, ValueError, WriterEpochRefused):
        unavailable = NativePreparationError("selected Dispatch native serving launch unavailable")
        print(json.dumps(unavailable.report()), file=sys.stderr)
        raise SystemExit(REFUSED_EXIT) from None
