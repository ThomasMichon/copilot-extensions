"""Minimal venue transport interface and Copilot Driver registration model.

Every execution venue (Local, Container, CodeSpace, Mesh SSH) implements the
same four-method ``VenueTransport`` contract over the standalone Copilot Driver
(``agent-remote-driver`` / ``copilot-driver-core``). Network or SSH outages
raise ``TransportUnavailableError`` so reconciliation keeps the session
``DISCONNECTED`` rather than mistaking an unreachable target for a dead Host.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from ssh_manager import LocalForward, PrivateUnixForward, SSHConfig, UnixEndpoint


class TransportUnavailableError(RuntimeError):
    """Raised when a venue transport or SSH path is temporarily unreachable."""


class LaunchOriginUnconfirmed(TransportUnavailableError):
    """Unresolved launch provenance must not release placement ownership."""


class LaunchNotStarted(TransportUnavailableError):
    """A positive execution refusal proves no SessionHost was launched."""


@dataclass(frozen=True)
class VenueCapabilities:
    """Venue-specific policy flags honored by passive reconciliation."""

    allow_passive_probe: bool = True
    allow_wake_on_reconcile: bool = True


@dataclass(frozen=True)
class HostRegistration:
    """Live SessionHost registration discovered from Copilot Driver files."""

    session_id: str
    launch_id: str
    remote_port: int
    host_pid: int
    host_start_ticks: int | None = None
    boot_id: str | None = None
    pidns: str | None = None
    host: str = "127.0.0.1"
    protocol_version: int = 2


@runtime_checkable
class TcpTunnelHandle(Protocol):
    """Active local endpoint forwarding to a target SessionHost port."""

    @property
    def local_host(self) -> str: ...

    @property
    def local_port(self) -> int: ...

    async def close(self) -> None: ...


@runtime_checkable
class UnixTunnelHandle(Protocol):
    @property
    def unix_endpoint(self) -> UnixEndpoint: ...

    async def close(self) -> None: ...


TunnelHandle = TcpTunnelHandle | UnixTunnelHandle


def create_tcp_forward(config: SSHConfig, remote_port: int, redact: bool) -> LocalForward:
    from ssh_manager import LocalForward

    return LocalForward(config, remote_port, redact_diagnostics=redact)


def tunnel_dial(tunnel: TunnelHandle) -> tuple[str | UnixEndpoint, int | None]:
    if isinstance(tunnel, UnixTunnelHandle):
        return tunnel.unix_endpoint, None
    return tunnel.local_host, tunnel.local_port


@dataclass
class UnixForwardTunnel:
    """Keep the SSH Manager owner even if no endpoint has been admitted yet."""

    forward: PrivateUnixForward = field(repr=False)
    on_close: Callable[[], None] | None = field(default=None, repr=False)
    _endpoint: UnixEndpoint | None = field(default=None, init=False, repr=False)

    @property
    def unix_endpoint(self) -> UnixEndpoint:
        if self._endpoint is None:
            raise TransportUnavailableError("private-tunnel-unavailable")
        return self._endpoint

    async def establish(self, *, before_exec: Callable[[int, int], Awaitable[None]] | None = None) -> None:
        self._endpoint = (
            await self.forward.establish(before_exec=before_exec)
            if before_exec is not None else await self.forward.establish()
        )

    async def close(self) -> None:
        await self.forward.cancel(self._endpoint)
        callback, self.on_close = self.on_close, None
        if callback is not None:
            callback()


@dataclass
class DirectTunnel:
    """No-op ``TunnelHandle`` for local loopback SessionHosts."""

    local_host: str
    local_port: int
    closed: bool = False

    async def close(self) -> None:
        self.closed = True


@runtime_checkable
class VenueTransport(Protocol):
    """Uniform venue boundary shared by Local, Container, CodeSpace, and Mesh SSH."""

    @property
    def venue_id(self) -> str: ...

    @property
    def capabilities(self) -> VenueCapabilities: ...

    async def is_target_awake(self) -> bool | None:
        """Return whether the target runtime is currently awake without waking it.

        Returns ``False`` for stopped targets (for example a stopped CodeSpace),
        ``True`` when awake, or ``None`` when liveness cannot be determined
        without probing. Raises ``TransportUnavailableError`` on transport failure.
        """
        ...

    async def list_registrations(self, session_id: str) -> list[HostRegistration]:
        """Read live Copilot Driver registration files for ``session_id``.

        Raises ``TransportUnavailableError`` when the target cannot be reached;
        returns an empty list only when the target was reached and has no live
        registration for ``session_id``.
        """
        ...

    async def open_tunnel(self, reg: HostRegistration) -> TunnelHandle:
        """Open (or return a direct) local tunnel reaching ``reg.remote_port``."""
        ...

    async def launch(
        self,
        *,
        session_id: str,
        launch_id: str,
        secret_hex: str,
        env: Mapping[str, str] | None = None,
    ) -> HostRegistration:
        """Ensure the Copilot Driver is available on the target and start a detached SessionHost."""
        ...

    async def stop_host(self, reg: HostRegistration) -> bool:
        """Issue an idempotent best-effort stop for ``reg``.

        Local implementations must verify PID/start-tick identity before signaling.
        """
        ...


@runtime_checkable
class DispatchGuardedLaunch(Protocol):
    """A venue that can defer launch admission until its actual dispatch boundary."""

    launch_dispatch_guard: bool

    async def launch(
        self, *, session_id: str, launch_id: str, secret_hex: str,
        before_dispatch: LaunchAdmission,
    ) -> HostRegistration: ...


@dataclass(frozen=True)
class LaunchInputPermit:
    is_current: Callable[[], bool]
    withdraw: Callable[[], Awaitable[None]]


LaunchAdmission = Callable[[], Awaitable[LaunchInputPermit | None]]


def _as_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _as_non_empty_str(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value


REMOTE_PID_OBSERVER = (
    "import os,sys,uuid\n"
    "if not os.path.exists('/proc/self'):\n"
    " for _ in sys.argv[1:]:print('UNKNOWN')\n"
    " raise SystemExit(0)\n"
    "for spec in sys.argv[1:]:\n"
    " pid_s,_,identity=spec.partition(':');ticks_s,_,namespace=identity.partition(':')\n"
    " boot,_,pidns=namespace.partition(':')\n"
    " if boot:\n"
    "  try:\n"
    "   local_boot=open('/proc/sys/kernel/random/boot_id').read().strip();local_ns=os.readlink('/proc/self/ns/pid')\n"
    "  except OSError:local_boot=local_ns=None\n"
    "  if local_boot!=boot:\n"
    "   try:changed=bool(local_ns and uuid.UUID(local_boot)!=uuid.UUID(boot))\n"
    "   except (ValueError,TypeError,AttributeError):changed=False\n"
    "   print('REBOOT' if changed else 'UNKNOWN');continue\n"
    "  if local_ns!=pidns:print('UNKNOWN');continue\n"
    " try:\n"
    "  raw=open(f'/proc/{int(pid_s)}/stat','rb').read()\n"
    " except (FileNotFoundError,ProcessLookupError):\n"
    "  print('DEAD');continue\n"
    " except OSError:\n"
    "  print('UNKNOWN');continue\n"
    " if b')' not in raw:\n"
    "  print('UNKNOWN');continue\n"
    " fields=raw.rpartition(b')')[2].split()\n"
    " if len(fields)<20:\n"
    "  print('UNKNOWN');continue\n"
    " if fields[0] in (b'Z',b'X',b'x'):\n"
    "  print('DEAD');continue\n"
    " try:\n"
    "  actual=int(fields[19].decode('ascii'))\n"
    " except (UnicodeDecodeError,ValueError):\n"
    "  print('UNKNOWN');continue\n"
    " if ticks_s and actual!=int(ticks_s):\n"
    "  print('DEAD')\n"
    " else:\n"
    "  print('ALIVE')\n"
)


def registration_from_driver_hint(
    hint: Mapping[str, object],
    *,
    session_id: str,
    instance: Mapping[str, object] | None = None,
    host: str = "127.0.0.1",
) -> HostRegistration | None:
    """Convert one ``far_side_v2`` listing hint dict into a ``HostRegistration``.

    Returns ``None`` if required fields are missing or out of bounds.
    """
    launch_id = _as_non_empty_str(hint.get("launch_id"))
    port = _as_int(hint.get("port"))
    host_pid = _as_int(hint.get("host_pid"))
    if launch_id is None or port is None or host_pid is None:
        return None
    if not (1 <= port <= 65535) or host_pid <= 0:
        return None

    raw_ticks = hint.get("host_start_ticks")
    start_ticks: int | None = None
    if raw_ticks is not None:
        start_ticks = _as_int(raw_ticks)
        if start_ticks is None or start_ticks < 0:
            return None

    boot_id = _as_non_empty_str(hint.get("boot_id"))
    pidns = _as_non_empty_str(hint.get("pidns"))
    if instance is not None:
        if boot_id is None:
            boot_id = _as_non_empty_str(instance.get("boot_id"))
        if pidns is None:
            pidns = _as_non_empty_str(instance.get("pidns"))

    return HostRegistration(
        session_id=session_id,
        launch_id=launch_id,
        remote_port=port,
        host_pid=host_pid,
        host_start_ticks=start_ticks,
        boot_id=boot_id,
        pidns=pidns,
        host=host,
        protocol_version=2,
    )


def select_registration(
    registrations: Sequence[HostRegistration],
    *,
    session_id: str,
    preferred_launch_id: str | None = None,
) -> HostRegistration | None:
    """Pick the matching live registration for ``session_id``.

    When ``preferred_launch_id`` is set, only an exact launch match is returned
    so a pinned handshake secret is never sent to a different incarnation. When
    ``preferred_launch_id`` is ``None`` (broad rediscovery), the newest matching
    registration is selected deterministically.
    """
    candidates = [reg for reg in registrations if reg.session_id == session_id]
    if not candidates:
        return None
    if preferred_launch_id is not None:
        for reg in candidates:
            if reg.launch_id == preferred_launch_id:
                return reg
        return None
    return max(
        candidates,
        key=lambda reg: (
            reg.host_start_ticks if reg.host_start_ticks is not None else -1,
            reg.host_pid,
            reg.launch_id,
        ),
    )
