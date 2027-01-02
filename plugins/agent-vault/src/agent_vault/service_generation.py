"""Incoming-first Vault endpoints and exclusive credential-work custody."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import logging
import os
from pathlib import Path
import re
import socket
import sys
import time
from typing import TYPE_CHECKING, Any

from single_instance_lease import AlreadyRunningError, SingleInstance
from single_instance_lease.supersession import pid_alive as _pid_exists
from agent_procutil._daemon_instance_identity import runtime_slot_paths
from agent_procutil._short_runtime_slot import find_short_runtime_slot

from . import __version__, config, configuration
from .config import home_dir, installation_id
from .rendezvous import Endpoint, read_endpoint
from .service_connections import Closable, VaultConnections, settle_owned
from .service_handoff import AuthReceiver, send_auth_state
from .service_selection import SelectionCustodyUnavailable, selection_custody
from .service_unix_alias import UnixAlias, socket_identity
from .service_runtime import unix_server

if TYPE_CHECKING:
    from .service import VaultService
    from .service_predecessor import Predecessor

log = logging.getLogger(__name__)
PROTOCOL = 1
# Bound, after lease acquisition, for a live donor to finish its post-release auth send.
HANDOFF_SETTLE_SECONDS = 5.0


def pid_alive(pid: int | None) -> bool:
    if os.name != "nt":
        return _pid_exists(pid)
    if type(pid) is not int or pid <= 0:
        return False
    from zdd.private_windows_native import native

    api = native()
    handle = api.k.OpenProcess(0x1000 | 0x100000, False, pid)
    if not handle:
        return api.error() != 87
    try:
        return bool(api.k.WaitForSingleObject(handle, 0) != 0)
    finally:
        api.close(handle)


def slot_generation(slot: Path) -> str:
    try:
        value = (slot / ".runtime-bootstrap" / "runtime-generation").read_text(
            encoding="utf-8",
        ).strip()
    except OSError:
        value = ""
    return value if re.fullmatch(r"[0-9a-f]{32}", value) else slot.name


_PROCESS_LAYOUT = runtime_slot_paths(Path(sys.prefix).resolve())
PROCESS_SLOT = Path(_PROCESS_LAYOUT[1]) if _PROCESS_LAYOUT else Path(sys.prefix).resolve()
PROCESS_GENERATION = (
    slot_generation(PROCESS_SLOT) if PROCESS_SLOT.parent.name == "versions" else __version__
)


def valid_generation_health(response: object) -> bool:
    return bool(
        isinstance(response, dict) and response.get("ok") is True
        and type(response.get("pid")) is int and response["pid"] > 0
        and type(response.get("generation_protocol")) is int
        and response["generation_protocol"] == PROTOCOL
        and isinstance(response.get("runtime_generation"), str)
        and bool(response["runtime_generation"])
    )


def same_generation(response: dict[str, Any] | None) -> bool:
    return bool(
        response and valid_generation_health(response)
        and response["runtime_generation"] == PROCESS_GENERATION
    )


def selected_slot() -> Path | None:
    """Resolve the current logical selector, including compact runtime slots."""
    root = home_dir()
    try:
        name = (root / "current-version").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_+.-]{1,256}", name) or name in {".", ".."}:
        return None
    versions = root / "versions"
    try:
        return find_short_runtime_slot(versions, name) or versions / name
    except (OSError, ValueError):
        return None


def selected_generation() -> str | None:
    slot = selected_slot()
    try:
        return slot_generation(slot) if slot is not None else None
    except (OSError, ValueError):
        return None


def selected() -> bool:
    if PROCESS_SLOT.parent.name != "versions":
        return True  # Explicit source/development invocations have no installed marker.
    return selected_generation() == PROCESS_GENERATION


def generation_lease(root: Path) -> SingleInstance:
    key = hashlib.sha256(PROCESS_GENERATION.encode()).hexdigest()[:16]
    return SingleInstance(root, service=f"agent-vault-generation-{key}")


def generation_running() -> bool:
    lease = generation_lease(home_dir())
    try:
        lease.acquire()
    except AlreadyRunningError:
        return True
    lease.release()
    return False


def endpoint_health(endpoint: Endpoint | None) -> dict[str, Any] | None:
    """Probe the captured endpoint, never re-resolve it to a different process."""
    from . import service

    if endpoint is None or endpoint.installation_id != installation_id():
        return None
    expected_pid = endpoint.pid
    request = {"action": "ping", "health_only": True}
    if endpoint.transport == "pipe":
        endpoint = next((item for item in endpoint.alt if item.transport == "tcp"), None)
        if endpoint is None:
            return None
    try:
        if endpoint.transport == "unix" and not service.IS_WINDOWS:
            response = service._dial_unix(request, endpoint.address, timeout=0.25)
        elif endpoint.transport == "tcp":
            host, port = endpoint.tcp_host_port
            response = service._dial_tcp(request, host, port, timeout=0.25)
        else:
            return None
    except (OSError, ValueError, TypeError):
        return None
    return response if (
        isinstance(response, dict) and type(response.get("pid")) is int
        and response["pid"] == expected_pid
    ) else None


class ServiceGeneration:
    def __init__(
        self, service: VaultService, connections: VaultConnections,
        servers: list[asyncio.Server], pipes: list[Closable],
    ) -> None:
        from . import service as api

        self.api = api
        self.service = service
        self.connections = connections
        self.servers = servers
        self.pipes = pipes
        self.root = api.run_dir()
        self.writer = SingleInstance(home_dir(), service="agent-vault-credential-work")
        self.publication = SingleInstance(home_dir(), service="agent-vault-publication")
        self.generation_lease = generation_lease(home_dir())
        self.has_generation = False
        self.has_writer = False
        self.writer_acquired_at = 0.0
        self.socket: str | None = None
        self.pipe: str | None = None
        self.port: int | None = None
        self.requested_port = 0
        self.previous: Endpoint | None = None
        self.legacy_predecessor = False
        self.superseded = 0
        self.retiring: dict[str, Any] | None = None
        self.hooks_started = False
        self.receiver: AuthReceiver | None = None
        self.handoff_result = "not-requested"
        self.predecessor_writer_released = False
        self.predecessor: Predecessor | None = None
        self.predecessor_deadline = 0.0
        self.predecessor_retirement = "not-requested"
        self.aliases_after_exit = False
        self.writer_candidate_pid: int | None = None
        self.writer_predecessor: Predecessor | None = None
        self.writer_predecessor_retirement = "not-requested"
        self.unix_alias = UnixAlias(self.root, api.SOCKET_PATH)
        self.owned_sockets: dict[str, tuple[int, int]] = {}
        self.legacy_pipe_bound = False
        self.legacy_tcp_bound = False

    def _take_writer(self) -> bool:
        if self.has_writer:
            return True
        try:
            self.writer.acquire()
        except AlreadyRunningError as error:
            self.writer_candidate_pid = error.holder_pid
            return False
        self.has_writer = True
        self.writer_acquired_at = time.monotonic()
        return True

    def _legacy_writer_pending(self) -> bool:
        """Exclude an identity-captured predecessor that may write outside the lease.

        A bare discovery PID never blocks. A captured service owner defers
        mutable work until it exits or sends its release receipt; a refused
        retirement does not end that exclusion.
        """
        predecessor = self.predecessor
        return not (
            predecessor is None
            or self.predecessor_retirement in {"exited", "cold-retired"}
            or self.predecessor_writer_released
            or (self.receiver is not None and self.receiver.writer_released())
            or predecessor.exited()
        )

    def _handoff_pending(self) -> bool:
        """Let a donor that released its lease finish sending auth state."""
        receiver = self.receiver
        if (
            receiver is None or receiver.task is None or receiver.task.done()
            or self.previous is None or not pid_alive(self.previous.pid)
            or (self.predecessor is not None and self.predecessor.exited())
        ):
            return False
        settle = self.writer_acquired_at + HANDOFF_SETTLE_SECONDS
        if self.predecessor is not None:
            settle = max(settle, self.predecessor_deadline)
        return time.monotonic() < settle

    async def _tcp(self, port: int) -> None:
        listener = await asyncio.start_server(
            self.connections.callback("tcp"), host="127.0.0.1", port=port,
        )
        self.servers.append(listener)
        if self.port is None:
            self.port = listener.sockets[0].getsockname()[1]

    async def start(self, tcp_port: int | None) -> None:
        api = self.api
        if tcp_port is not None and tcp_port != 0:
            raise ValueError(
                "Static TCP ports are not supported; local agent-vault always uses "
                "a dynamic loopback port (0)"
            )
        self.requested_port = config.daemon_bind_port(configuration.resident_startup_context())
        self.service._runtime_can_work = False
        try:
            self.generation_lease.acquire()
        except AlreadyRunningError:
            self.service._shutdown = True
            return
        self.has_generation = True
        deadline = time.monotonic() + 60
        while True:
            try:
                self.publication.acquire()
                break
            except AlreadyRunningError:
                if not selected() or time.monotonic() >= deadline:
                    self.service._shutdown = True
                    return
                await asyncio.sleep(0.05)
        try:
            if not selected():
                self.service._shutdown = True
                return
            self.previous = read_endpoint(self.root)
            if (
                self.previous and self.previous.transport == "unix"
                and self.previous.address == api.SOCKET_PATH
                and self.previous.installation_id == installation_id()
            ):
                self.unix_alias.capture_previous(self.previous.pid)
            self.legacy_predecessor = bool(
                self.previous and pid_alive(self.previous.pid)
            )
            if (self.legacy_predecessor and self.previous is not None
                    and self.previous.pid is not None):
                from .service_predecessor import Predecessor

                self.predecessor = await asyncio.to_thread(
                    Predecessor.capture, self.previous, home_dir(),
                    getattr(self.service, "_instance_registry_root", None),
                )
                try:
                    self.receiver = AuthReceiver(self.root, self.previous.pid, PROCESS_GENERATION)
                    self.receiver.start()
                except Exception:
                    self.handoff_result = "private-channel-unavailable"
            replacing = bool(self.previous and pid_alive(self.previous.pid))
            can_work = (
                self._take_writer() and self.receiver is None
                and not self._legacy_writer_pending()
            )
            await self._capture_writer()
            suffix = f".{os.getpid()}"
            if not api.IS_WINDOWS:
                self.socket = api.SOCKET_PATH + suffix if replacing else api.SOCKET_PATH
                if os.path.exists(self.socket):
                    self.socket = api.SOCKET_PATH + suffix
                listener = await unix_server(
                    self.connections.callback("unix"), path=self.socket,
                )
                self.servers.append(listener)
                os.chmod(self.socket, 0o600)
                self._record_socket(self.socket)
            if api.IS_WINDOWS:
                self.pipe = api.PIPE_PATH + suffix if replacing else api.PIPE_PATH
                try:
                    self.pipes.extend(await api.start_pipe_server(
                        self.pipe, self.connections.callback("pipe"),
                    ))
                except Exception:
                    from .serving_context import ServingContextError

                    raise ServingContextError(
                        "named_pipe_unavailable",
                        "The serving Vault could not open its Windows named pipe",
                    ) from None
            await self._tcp(0)
            if not selected():
                self.service._shutdown = True
                return
            address = f"127.0.0.1:{self.port}"
            advertised = api.advertised_endpoint(
                is_windows=api.IS_WINDOWS, unix_bound=self.socket is not None,
                socket_path=self.socket or "", pipe_bound=bool(self.pipes),
                pipe_address=self.pipe, tcp_bound=True, tcp_address=address,
            )
            api.write_endpoint(
                self.root, advertised[0], advertised[1],
                installation_id=installation_id(), alt=advertised[2] or None,
            )
            self._write_pid()
            self.service._runtime_can_work = can_work
            from .service_cooperative_readiness import publish_capability

            publish_capability(self.root)
            if self.legacy_predecessor or self.writer_predecessor is not None:
                from .service_predecessor import GRACE_SECONDS

                self.predecessor_deadline = time.monotonic() + GRACE_SECONDS
                self.predecessor_retirement = "grace"
        finally:
            self.publication.release()

    def _write_pid(self) -> None:
        path = Path(self.api.PID_FILE)
        pending = path.with_name(path.name + f".{os.getpid()}.pending")
        pending.write_text(str(os.getpid()), encoding="utf-8")
        pending.replace(path)

    def _publish_writer_pid(self) -> bool:
        try:
            self.publication.acquire()
        except AlreadyRunningError:
            return False
        try:
            endpoint = read_endpoint(self.root)
            if not (
                selected() and endpoint and endpoint.pid == os.getpid()
                and endpoint.installation_id == installation_id()
            ):
                return False
            self._write_pid()
            return True
        finally:
            self.publication.release()

    def _record_socket(self, path: str) -> None:
        identity = socket_identity(path)
        if identity is None:
            raise OSError("Bound Unix socket identity unavailable")
        self.owned_sockets[path] = identity
        if path == self.api.SOCKET_PATH:
            self.unix_alias.publish()

    async def _legacy_aliases(self) -> bool:
        try:
            self.publication.acquire()
        except AlreadyRunningError:
            return False
        try:
            endpoint = read_endpoint(self.root)
            if not (
                selected() and endpoint and endpoint.pid == os.getpid()
                and endpoint.installation_id == installation_id()
            ):
                return False
            await self._bind_legacy_aliases()
            return bool(
                (not self.socket or self.api.SOCKET_PATH in self.owned_sockets)
                and (not self.pipe or self.pipe == self.api.PIPE_PATH or self.legacy_pipe_bound)
            )
        finally:
            self.publication.release()

    async def _bind_legacy_aliases(self) -> None:
        api = self.api
        if self.socket and self.socket != api.SOCKET_PATH:
            identity = self.unix_alias.dead_identity()
            if (
                identity is not None
                and socket_identity(api.SOCKET_PATH) == identity
                and await asyncio.to_thread(self._unix_stale, api.SOCKET_PATH)
                and socket_identity(api.SOCKET_PATH) == identity
            ):
                try:
                    os.unlink(api.SOCKET_PATH)
                except OSError:
                    log.warning("Legacy Unix alias unavailable; generation discovery remains active")
        if self.socket and self.socket != api.SOCKET_PATH and not os.path.lexists(api.SOCKET_PATH):
            try:
                listener = await unix_server(
                    self.connections.callback("unix"), path=api.SOCKET_PATH,
                )
                self.servers.append(listener)
                os.chmod(api.SOCKET_PATH, 0o600)
                self._record_socket(api.SOCKET_PATH)
            except OSError:
                log.warning("Legacy Unix alias unavailable; generation discovery remains active")
        if self.pipe and self.pipe != api.PIPE_PATH and not self.legacy_pipe_bound:
            if await asyncio.to_thread(api.pipe_absent, api.PIPE_PATH):
                try:
                    servers = await api.start_pipe_server(
                        api.PIPE_PATH, self.connections.callback("pipe"),
                    )
                    self.pipes.extend(servers)
                    self.legacy_pipe_bound = bool(servers)
                except Exception:
                    log.warning("Legacy pipe alias unavailable; generation discovery remains active")

    @staticmethod
    def _unix_stale(path: str) -> bool:
        with socket.socket(getattr(socket, "AF_UNIX"), socket.SOCK_STREAM) as peer:
            peer.settimeout(.25)
            try:
                peer.connect(path)
            except OSError as error:
                return error.errno in {errno.ECONNREFUSED, errno.ENOENT}
        return False

    async def _capture_writer(self) -> None:
        pid = self.writer_candidate_pid
        if (
            pid is None or (self.previous and pid == self.previous.pid)
            or self.writer_predecessor_retirement != "not-requested"
        ):
            return
        from .service_predecessor import Predecessor

        self.writer_predecessor = await asyncio.to_thread(
            Predecessor.capture_pid, pid, home_dir(),
            getattr(self.service, "_instance_registry_root", None),
        )
        self.writer_predecessor_retirement = (
            "grace" if self.writer_predecessor else "refused-owner"
        )

    async def tick(self) -> None:
        recovery_settled = await self._recover_predecessors()
        if self.retiring is not None:
            await self._retire()
            return
        endpoint = read_endpoint(self.root)
        if endpoint and endpoint.pid != os.getpid():
            status = await asyncio.to_thread(endpoint_health, endpoint)
            expected = selected_generation()
            if (
                status and valid_generation_health(status)
                and status.get("runtime_generation") != PROCESS_GENERATION
                and (expected is None or status.get("runtime_generation") == expected)
            ):
                self.superseded += 1
                if self.superseded >= 2:
                    self.retiring = status
                    await self._retire()
            else:
                self.superseded = 0
            return
        if not selected() or endpoint is None:
            return
        previous_exited = self.predecessor_retirement in {"exited", "cold-retired"}
        if self.previous and not previous_exited:
            previous_exited = bool(
                (self.predecessor and self.predecessor.exited())
                or not pid_alive(self.previous.pid)
            )
            if previous_exited:
                self.predecessor_retirement = "exited"
        if recovery_settled and self.predecessor_retirement == "grace":
            if previous_exited:
                self.predecessor_retirement = "exited"
            elif (
                time.monotonic() >= self.predecessor_deadline
                and not (self._take_writer() and self._handoff_pending())
            ):
                self.predecessor_retirement = await settle_owned(asyncio.to_thread(
                    self._retire_previous,
                ))
                previous_exited = bool(
                    self.predecessor and self.predecessor.exited()
                )
        if (
            recovery_settled and self.writer_predecessor_retirement == "grace"
            and self.writer_predecessor is not None
        ):
            if self.writer_predecessor.exited():
                self.writer_predecessor_retirement = "exited"
            elif time.monotonic() >= self.predecessor_deadline:
                self.writer_predecessor_retirement = await settle_owned(asyncio.to_thread(
                    self._retire_previous, self.writer_predecessor, True,
                ))
        if not self._take_writer():
            await self._capture_writer()
            return
        if not self.hooks_started and (
            self._legacy_writer_pending() or self._handoff_pending()
        ):
            return
        if not self.hooks_started:
            await self.close_handoff()
            if not self._publish_writer_pid():
                return
            self.service._runtime_can_work = True
            context = configuration.resident_startup_context()
            self.api.get_registry().run_startup(
                self.service,
                self.api.StartupContext(
                    kpdb=context.kpdb, group=context.group, vault_name=context.vault_name or "",
                    port=self.port or self.requested_port, run_dir=str(self.root),
                ),
            )
            self.hooks_started = True
        if not self.aliases_after_exit:
            self.aliases_after_exit = await self._legacy_aliases()

    async def _recover_predecessors(self) -> bool:
        settled = True
        for target, status in (
            (self.predecessor, "predecessor_retirement"),
            (self.writer_predecessor, "writer_predecessor_retirement"),
        ):
            if target is not None and getattr(target, "custody", None) is not None:
                if await settle_owned(asyncio.to_thread(target.recover)):
                    setattr(self, status, "refused-native-retirement")
                else:
                    settled = False
        return settled

    async def settle_retirements(self) -> None:
        self.service._runtime_can_work = False
        while not await self._recover_predecessors():
            await asyncio.sleep(.5)

    async def _retire(self) -> None:
        if self.retiring is None:
            return
        self.service._runtime_can_work = False
        relay = getattr(self.service, "_federated_relay", None)
        if relay is not None:
            await settle_owned(relay.pause())
        if self.connections.work:
            return
        if self._legacy_writer_pending():
            # Keep the lease (and so the exclusion) until the pre-lease writer is gone;
            # releasing now would let a successor overlap it.
            return
        expected = selected_generation()
        if expected is None or self.retiring.get("runtime_generation") == expected:
            from .cutover import build_auth_state

            payload = build_auth_state(self.service)
            released = self._release_writer()
            await settle_owned(asyncio.to_thread(
                send_auth_state, self.retiring, payload, writer_released=released,
            ))
        else:
            self._release_writer()
        self.service._shutdown = True

    def _release_writer(self) -> bool:
        if not getattr(self, "has_writer", False):
            return False
        self.writer.release()
        self.has_writer = False
        return True

    def _retire_previous(self, predecessor: Predecessor | None = None, writer: bool = False) -> str:
        predecessor = predecessor if predecessor is not None else self.predecessor
        if predecessor is None:
            return "refused-owner"
        try:
            self.publication.acquire()
        except AlreadyRunningError:
            return "refused-publication"
        try:
            def current() -> bool:
                endpoint = read_endpoint(self.root)
                selected_owner = bool(
                    selected() and endpoint and endpoint.pid == os.getpid()
                    and endpoint.installation_id == installation_id()
                )
                if not selected_owner or not writer:
                    return selected_owner
                if self.has_writer:
                    return False
                try:
                    self.writer.acquire()
                except AlreadyRunningError as error:
                    return error.holder_pid == predecessor.pid
                self.writer.release()
                return False

            try:
                with selection_custody(home_dir(), PROCESS_SLOT):
                    result = predecessor.retire(current)
            except SelectionCustodyUnavailable:
                return "refused-selection-custody"
            log.info("Vault predecessor retirement: %s", result)
            return result
        finally:
            self.publication.release()

    def handoff_advertisement(self) -> dict[str, Any] | None:
        return self.receiver.advertisement() if self.receiver is not None else None

    async def close_handoff(self) -> None:
        if self.receiver is not None:
            from .cutover import apply_auth_state

            receiver, self.receiver = self.receiver, None
            await receiver.close()
            # Retain the receipt beyond the receiver so a failed publication cannot lose it.
            self.predecessor_writer_released = (
                self.predecessor_writer_released or receiver.writer_released()
            )
            payload = receiver.take()
            if payload is not None and selected():
                warmed = apply_auth_state(self.service, payload)
                self.handoff_result = "warmed" if warmed else "no-unexpired-state"
            else:
                self.handoff_result = "no-compatible-state"

    def cleanup(self) -> None:
        self.service._runtime_can_work = False
        try:
            self.publication.acquire()
        except AlreadyRunningError:
            pass
        else:
            try:
                self.api.clear_endpoint(self.root)
                for path, identity in self.owned_sockets.items():
                    if path == self.api.SOCKET_PATH and not self.unix_alias.owned_by_current():
                        continue
                    if socket_identity(path) == identity:
                        with contextlib.suppress(FileNotFoundError):
                            os.unlink(path)
                pid = Path(self.api.PID_FILE)
                with contextlib.suppress(FileNotFoundError, ValueError):
                    if int(pid.read_text(encoding="utf-8").strip()) == os.getpid():
                        pid.unlink()
            finally:
                self.publication.release()
        self._release_writer()
        if self.has_generation:
            self.generation_lease.release()
            self.has_generation = False


def ensure_selected(timeout: float = 60.0) -> bool:
    """Ensure the selected generation, waiting up to timeout seconds (60 by default)."""
    from . import service
    from .launch import request_interactive_owner, spawn_service
    from .serving_context import ServingContextError, verified_windows_owner

    def ready(status: dict[str, Any] | None) -> bool:
        return bool(
            status is not None and same_generation(status) and status.get("accepting_work") is True
            and (not service.IS_WINDOWS or verified_windows_owner(status))
        )

    def _report_unready(
        elapsed: float,
        endpoint: Any,
        status: dict[str, Any] | None,
        *,
        selection_valid: bool,
        run_directory: Any,
    ) -> None:
        import contextlib as _contextlib
        import sys as _sys

        if not selection_valid:
            sel_fn = globals().get("selected_generation")
            current_sel = sel_fn() if callable(sel_fn) else None
            reason = (
                f"selection-superseded (selected={current_sel!r}, "
                f"expected={PROCESS_GENERATION!r})"
            )
        elif endpoint is None:
            reason = f"no-endpoint (run_dir={run_directory})"
        elif status is None:
            reason = (
                f"endpoint-unreachable (pid={getattr(endpoint, 'pid', None)}, "
                f"transport={getattr(endpoint, 'transport', None)})"
            )
        elif not same_generation(status):
            reason = (
                f"generation-mismatch (pid={status.get('pid')}, "
                f"observed={status.get('runtime_generation')!r}, "
                f"expected={PROCESS_GENERATION!r})"
            )
        else:
            reason = (
                f"not-accepting-work (pid={status.get('pid')}, "
                f"accepting_work={status.get('accepting_work')!r}, "
                f"predecessor_retirement={status.get('predecessor_retirement')!r}, "
                f"auth_handoff={status.get('auth_handoff')!r})"
            )
        message = f"agent-vault ensure-selected not ready after {elapsed:.1f}s: {reason}"
        logger = globals().get("log")
        if logger is not None and callable(getattr(logger, "warning", None)):
            logger.warning("%s", message)
        with _contextlib.suppress(OSError):
            print(message, file=_sys.stderr)

    run_directory = service.run_dir()
    if not selected():
        _report_unready(0.0, None, None, selection_valid=False, run_directory=run_directory)
        return False
    endpoint = read_endpoint(run_directory)
    status = endpoint_health(endpoint)
    if ready(status):
        if selected():
            return True
        _report_unready(0.0, endpoint, status, selection_valid=False, run_directory=run_directory)
        return False
    if not selected():
        _report_unready(0.0, endpoint, status, selection_valid=False, run_directory=run_directory)
        return False
    try:
        handed_off = request_interactive_owner()
    except ServingContextError as error:
        log.warning("Vault launch refused (%s): %s", error.code, error)
        print(f"Vault launch refused ({error.code}): {error}", file=sys.stderr)
        return False
    if not handed_off:
        spawn_service(["--foreground", "--persistent"])
    started = time.monotonic()
    deadline = started + timeout
    now = started
    while (now := time.monotonic()) < deadline:
        if not selected():
            _report_unready(
                max(0.0, now - started), endpoint, status,
                selection_valid=False, run_directory=run_directory,
            )
            return False
        endpoint = read_endpoint(run_directory)
        status = endpoint_health(endpoint)
        if ready(status):
            if selected():
                return True
            _report_unready(
                max(0.0, now - started), endpoint, status,
                selection_valid=False, run_directory=run_directory,
            )
            return False
        time.sleep(0.1)
    _report_unready(
        max(0.0, now - started), endpoint, status,
        selection_valid=selected(), run_directory=run_directory,
    )
    return False
