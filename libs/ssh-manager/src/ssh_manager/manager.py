"""ConnectionManager -- SSH ControlMaster connection pool.

Owns one SSH ControlMaster connection per unique remote host. All plugins
that need SSH go through this manager to share multiplexed connections.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import math
import os
import subprocess
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from .carrier import CarrierLease, CarrierUnavailable, PersistentCarrier
from .carrier_protocol import _Process
from .command_retry import (  # noqa: F401 -- re-exported for existing importers
    TRANSIENT_SSH_STDERR,
    exec_with_retry,
    is_transient_ssh_failure,
)
from .config_sources import ConfigSource, SSHConfig
from .confirmed_forwards import (
    ForwardConfirmationError, confirm_session_forwards, session_forward_pairs,
)
from .connection_info import ConnectionInfo as ConnectionInfo
from .connection_info import DirectConnectionRetirement, carrier_transport_identity as _carrier_transport_identity
from .connection_info import BeforeInput, GuardedInputCleanupStarted, capture_before_deadline, hangup_stdio, write_guarded_input
from .forward_ownership import MULTIPLEX_OFF_OPTIONS, owned_forward_args
from .manager_redaction import (
    HostPolicy,
    PolicyDial,
    launch_retryable,
    policy_exit,
    shown,
    terminate_to_completion,
)
from .platform import (
    PlatformInfo,
    detect_platform,
    ensure_socket_dir,
    socket_path_for_host,
)
from .process import PROCESS_CLEANUP_TIMEOUT, TERMINATE_GRACE, terminate_ssh_process_tree
from .proxy import create_ssh_subprocess, redaction_kwargs
from .redaction import Policy, RedactedSSHConnectionError
from .self_contained_launch import self_contained_launch

log = logging.getLogger("ssh-manager")

# Max bytes for a single newline-delimited frame read from a multiplexed stdio
# channel. asyncio's StreamReader defaults to 64 KiB per line; ACP
# `session/update` frames carrying a large tool result can exceed that in one
# frame, overflowing readline() and tearing down the channel ("Connection
# closed"). Mirror the acp library's 50 MB default so remote ACP sessions match
# local ones.
_STDIO_CHANNEL_LIMIT_BYTES = 50 * 1024 * 1024
EXEC_COMMAND_CLEANUP_TIMEOUT = PROCESS_CLEANUP_TIMEOUT


# Module-level default instance (lazy-initialized)
_default_manager: ConnectionManager | None = None


def get_default_manager() -> ConnectionManager:
    """Return the process-wide default ConnectionManager.

    Creates one on first call. For testing, create your own instance.
    """
    global _default_manager
    if _default_manager is None:
        _default_manager = ConnectionManager()
    return _default_manager


async def _terminate_process_tree(
    proc: asyncio.subprocess.Process, *, grace: float = TERMINATE_GRACE, redact: Policy = False,
) -> None:
    """Terminate an SSH child and any children it spawned, deferring a
    cancellation of this caller until that ends (see :func:`terminate_to_completion`)."""
    await terminate_to_completion(
        functools.partial(terminate_ssh_process_tree, proc, grace=grace), redact,
    )


@dataclass
class CommandResult:
    """Result of a remote command execution."""

    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def check(self) -> None:
        """Raise if the command failed."""
        if self.timed_out:
            raise TimeoutError(
                f"SSH command timed out. stderr: {self.stderr}"
            )
        if self.exit_code != 0:
            raise subprocess.CalledProcessError(
                self.exit_code, "ssh", self.stdout, self.stderr
            )


class ConnectionManager:
    """Owns one SSH ControlMaster connection per remote host.

    Thread-safe via per-host async locks. Supports both ControlMaster
    multiplexing (Unix) and direct SSH fallback (Windows).

    ``redact_diagnostics`` (default off; also accepted per call by
    ``ensure_connected``, ``exec_command`` and ``disconnect``, and sticky for a
    host key once used, from then on even in a call already running) keeps
    those calls -- reconnects, retries and teardown, ``disconnect_all``
    included -- value-free: no log record, exception or dial-log entry names a
    host key, destination, socket, argv, command or ssh output. Logs show
    ``<redacted>``, the dial log is skipped, launches use
    :func:`~ssh_manager.proxy.create_ssh_subprocess`'s redaction (a launch
    already running keeps its launch-time mode), and failures leave as in
    :mod:`ssh_manager.redaction`. Stdio channels and carriers are outside the
    policy.
    """

    # Immutable class defaults keep a manager built without ``__init__`` (as
    # some callers' fixtures do) working with the policy off.
    _redact: bool = False
    _redacted_hosts: frozenset[str] = frozenset()

    def __init__(
        self, platform: PlatformInfo | None = None, *, redact_diagnostics: bool = False,
    ) -> None:
        self._platform = platform or detect_platform()
        self._redact = redact_diagnostics
        # Host keys ever used under the policy: it stays on for them, whoever calls.
        self._redacted_hosts = frozenset()
        self._connections: dict[str, ConnectionInfo] = {}
        self._direct_retirement = DirectConnectionRetirement()
        self._carriers: dict[str, PersistentCarrier] = {}
        self._carrier_hosts: dict[str, str] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._global_lock = asyncio.Lock()
        self._carrier_lock = asyncio.Lock()

    @property
    def platform(self) -> PlatformInfo:
        return self._platform

    def redacts(self, host: str) -> bool:
        """Whether the redaction policy is on for ``host``."""
        return self._redact or host in self._redacted_hosts

    async def _get_lock(self, host: str) -> asyncio.Lock:
        """Get or create a per-host lock."""
        async with self._global_lock:
            if host not in self._locks:
                self._locks[host] = asyncio.Lock()
            return self._locks[host]

    @policy_exit("connect")
    async def ensure_connected(
        self,
        host: str,
        config_source: ConfigSource,
        port_forwards: list[str] | None = None,
        *,
        preserve_existing_forwards: bool = False,
        confirm_session_remote_forwards: bool = False,
        retry_retired_direct: bool = False,
        redact_diagnostics: Policy = False,
    ) -> ConnectionInfo:
        """Ensure a master connection exists for the given host.

        Idempotent -- if a matching connection already exists and is
        healthy, returns it. If port_forwards differ from an existing
        connection, disconnects and reconnects with the new forwards.
        Multiplexed callers may require acknowledgement of session forwards
        separately from any profile forwarding. Direct connections do not
        provide this confirmation.
        Set ``retry_retired_direct`` only when the caller owns the pending
        disconnect and may retry its cleanup before reconnecting.
        ``redact_diagnostics``: see the class docstring.
        """
        redact = redact_diagnostics
        lock = await self._get_lock(host)
        async with lock:
            if host in self._direct_retirement.pending:
                if not retry_retired_direct:
                    raise RuntimeError("SSH disconnect is pending")
                await self._finish_direct_disconnect_unlocked(host, redact)
            existing = self._connections.get(host)
            forwards = (
                list(existing.port_forwards)
                if preserve_existing_forwards and existing is not None
                else list(port_forwards or ())
            )
            if forwards and confirm_session_remote_forwards and not self._platform.supports_control_master:
                raise ForwardConfirmationError()
            confirm = bool(forwards) and (
                confirm_session_remote_forwards or (
                    existing is not None and existing.session_forwards_confirmed
                    and sorted(existing.port_forwards) == sorted(forwards)
                )
            )

            # Check existing connection
            if host in self._connections:
                existing = self._connections[host]
                # Off-load the config fetch. For a CodespaceConfigSource this
                # runs a blocking ``gh codespace ssh --config``, which on a
                # *Shutdown* CodeSpace cold-starts the box and can block for
                # 60-120s. Left on the event loop that blocking call would freeze
                # the daemon's /health endpoint and trip the serving watchdog,
                # force-exiting the daemon mid-connect (#166). to_thread keeps the
                # loop serving while the boot proceeds.
                config = await asyncio.to_thread(config_source.get_ssh_config)

                # Verify identity matches (same user, host, port, proxy)
                if existing.connection_identity != config.connection_identity:
                    log.info(
                        "Connection identity changed for %s, reconnecting",
                        shown(redact, host),
                    )
                    await self._disconnect_unlocked(host)
                elif sorted(existing.port_forwards) != sorted(forwards) or (
                    confirm and not existing.session_forwards_confirmed
                ):
                    log.info(
                        "Port forwards changed for %s, reconnecting",
                        shown(redact, host),
                    )
                    await self._disconnect_unlocked(host)
                elif existing.master_process and existing.master_process.returncode is not None:
                    log.info(
                        "Master process died for %s (rc=%d), reconnecting",
                        shown(redact, host),
                        existing.master_process.returncode,
                    )
                    await self._disconnect_unlocked(host)
                else:
                    return existing

            # Establish new connection
            config = await asyncio.to_thread(config_source.get_ssh_config)
            env = getattr(config_source, "gh_env", None)
            return await self._connect(host, config, forwards, confirm=confirm, env=env, redact=redact)

    async def _connect(
        self,
        host: str,
        config: SSHConfig,
        port_forwards: list[str],
        *,
        confirm: bool = False,
        env: dict[str, str] | None = None,
        redact: Policy = False,
    ) -> ConnectionInfo:
        """Establish a new master SSH connection."""
        ensure_socket_dir(self._platform)

        pairs = session_forward_pairs(config, port_forwards) if confirm else []
        socket = socket_path_for_host(
            self._platform,
            config.hostname or config.host_alias,
            config.user,
            config.port,
            namespace=f"{host}:{uuid.uuid4().hex}" if pairs else host,
        )

        if self._platform.supports_control_master:
            proc = await self._connect_with_retry(
                config, socket, [] if pairs else port_forwards, env=env, target=host, redact=redact,
                foreground=bool(pairs),
            )
            if pairs:
                try:
                    await confirm_session_forwards(config, socket, pairs, env=env, redact=redact)
                    if proc.returncode is not None:
                        raise ForwardConfirmationError()
                except BaseException:
                    await _terminate_process_tree(proc, redact=redact)
                    raise
        else:
            # Direct mode -- no persistent master process
            proc = None
            log.info(
                "Platform does not support ControlMaster; using direct SSH for %s",
                shown(redact, host),
            )

        info = ConnectionInfo(
            host=host,
            config=config,
            socket_path=socket,
            master_process=proc,
            platform=self._platform,
            port_forwards=port_forwards,
            connection_identity=config.connection_identity,
            env=env,
            session_forwards_confirmed=bool(pairs),
        )
        self._connections[host] = info

        log.info(
            "Connected to %s (mode=%s, socket=%s)",
            shown(redact, host),
            self._platform.mode.value,
            shown(redact, socket),
        )
        return info

    async def _connect_with_retry(
        self,
        config: SSHConfig,
        socket: Path,
        port_forwards: list[str],
        *,
        env: dict[str, str] | None = None,
        attempts: int = 3,
        target: str = "",
        redact: Policy = False,
        foreground: bool = False,
    ) -> asyncio.subprocess.Process:
        """Start the ControlMaster, retrying a transient tunnel reset (2 s, 4 s).
        Each attempt is one dial-log line for *target* (none under ``redact``,
        read as the attempt ends, whose entries would name the target and its failure)."""
        from .dial_log import account_of

        delay = 2.0
        for attempt in range(1, attempts + 1):
            try:
                with PolicyDial(redact, target or config.ssh_target, "control_master",
                                attempt=attempt, account=account_of(env)) as dial:
                    proc = await self._start_control_master(
                        config, socket, port_forwards, env=env, redact=redact,
                        **({"foreground": True} if foreground else {}),
                    )
                    dial.outcome = "ok"
                    return proc
            except ConnectionError as exc:
                if attempt >= attempts or not launch_retryable(exc):
                    raise
                log.warning(
                    "SSH connect to %s failed (attempt %d/%d); retrying in %.0fs: %s",
                    shown(redact, config.ssh_target), attempt, attempts, delay,
                    shown(redact, exc),
                )
                await asyncio.sleep(delay)
                delay *= 2
        raise ConnectionError(
            f"ControlMaster failed to establish for {shown(redact, config.ssh_target)}"
        )

    async def _start_control_master(
        self,
        config: SSHConfig,
        socket: Path,
        port_forwards: list[str],
        *,
        env: dict[str, str] | None = None,
        redact: Policy = False,
        foreground: bool = False,
    ) -> asyncio.subprocess.Process:
        """Start an SSH ControlMaster process."""
        args = self._base_ssh_args(config)
        args.extend([
            "-o", f"ControlPath={socket}",
            "-o", "ControlMaster=yes",
            "-o", f"ControlPersist={'no' if foreground else 'yes'}",
            "-N",  # no remote command -- just hold the connection
        ])
        if foreground and any(key == "forkafterauthentication" for key, _ in config.effective_config):
            args.extend(["-o", "ForkAfterAuthentication=no"])

        for fwd in port_forwards:
            args.append(fwd)  # e.g., "-R 9857:localhost:9857"

        args.append(config.ssh_target)

        log.debug("Starting ControlMaster: %s", shown(redact, " ".join(args)))

        proc = await create_ssh_subprocess(
            *args,
            config=config,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL if foreground else asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL if foreground else asyncio.subprocess.PIPE,
            env=env,
            **redaction_kwargs(redact),
        )

        # Wait briefly for connection to establish or fail
        try:
            await asyncio.wait_for(self._wait_for_socket(socket), timeout=15.0)
        except asyncio.CancelledError:
            await _terminate_process_tree(proc, redact=redact)
            raise
        except (TimeoutError, asyncio.TimeoutError):
            if redact:
                await _terminate_process_tree(proc, redact=redact)
                raise RedactedSSHConnectionError(
                    "connect", "ConnectionError",
                    detail="SSH ControlMaster failed to establish; ssh output withheld",
                ) from None
            stderr = ""
            if proc.stderr:
                try:
                    raw = await asyncio.wait_for(proc.stderr.read(4096), timeout=2.0)
                    stderr = raw.decode(errors="replace")
                except (TimeoutError, Exception):  # noqa: S110
                    pass  # best-effort stderr capture
            await _terminate_process_tree(proc, redact=redact)
            raise ConnectionError(
                f"ControlMaster failed to establish for {config.ssh_target}: {stderr}"
            ) from None

        return proc

    async def _wait_for_socket(self, socket: Path) -> None:
        """Wait for the ControlMaster socket to appear."""
        for _ in range(150):  # 15s at 0.1s intervals
            if socket.exists():
                return
            await asyncio.sleep(0.1)
        raise TimeoutError(f"Socket {socket} did not appear")

    def _base_ssh_args(self, config: SSHConfig) -> list[str]:
        """Build base SSH arguments from config (reused for all operations)."""
        args = ["ssh"]

        if config.config_file:
            args.extend(["-F", config.config_file])
        if config.port:
            args.extend(["-p", str(config.port)])
        if config.identity_file:
            args.extend(["-i", config.identity_file])

        args.extend([
            "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=30",
            # Ride out a brief tunnel stall (30 s x 6 = 180 s, up from
            # OpenSSH's default of 3) instead of dropping a live session.
            "-o", "ServerAliveCountMax=6",
            "-o", "TCPKeepAlive=yes",
            "-o", "BatchMode=yes",
            "-T",  # no PTY
        ])

        for key, val in config.extra_options.items():
            args.extend(["-o", f"{key}={val}"])

        return args

    def _mux_ssh_args(self, info: ConnectionInfo) -> list[str]:
        """Build SSH args that use the existing ControlMaster socket.

        In direct mode (Windows), also includes port forwards since there
        is no persistent master connection to carry them.
        """
        args = self._base_ssh_args(info.config)
        if info.session_forwards_confirmed:
            args[1:1] = [
                "-S", str(info.socket_path), "-o", "ControlMaster=no",
                "-o", "ControlPersist=no", "-o", "ProxyCommand=false",
                "-o", "ClearAllForwardings=yes",
            ]
        elif info.multiplexed:
            args.extend([
                "-o", f"ControlPath={info.socket_path}",
                "-o", "ControlMaster=no",
            ])
        else:
            # Direct mode: port forwards must be on every SSH invocation
            # (no master connection to carry them).
            # Each forward may be "-R host:port" (two tokens) or a single
            # string — split on the first space to handle both forms.
            for fwd in info.port_forwards:
                parts = fwd.split(None, 1)
                args.extend(parts)
        return args

    @policy_exit("exec")
    async def exec_command(
        self,
        host: str,
        command: str,
        timeout: float | None = 60.0,
        input_bytes: bytes | None = None,
        before_input: BeforeInput | None = None,
        *,
        on_output: Callable[[str, bytes], None] | None = None,
        redact_diagnostics: Policy = False,
    ) -> CommandResult:
        """Run a command over the multiplexed (or direct) SSH connection.

        When ``input_bytes`` is given it is written to the remote command's
        stdin instead of embedding large payloads in the command line.

        Returns a CommandResult with stdout, stderr, exit code, and
        timeout status. Does not raise on nonzero exit -- call
        result.check() if you want exceptions. ``redact_diagnostics``: see the
        class docstring; the result itself is returned as-is.
        """
        redact = redact_diagnostics
        if host not in self._connections:
            raise RuntimeError(
                f"No connection to {shown(redact, host)}. Call ensure_connected() first."
            )

        info = self._connections[host]
        args = self._mux_ssh_args(info)
        if timeout is not None and "ConnectTimeout=15" in args:
            args[args.index("ConnectTimeout=15")] = (
                f"ConnectTimeout={max(1, math.ceil(timeout))}"
            )
        args.append(info.config.ssh_target)
        args.append(command)

        log.debug("exec_command on %s: %s", shown(redact, host), shown(redact, command))
        started = time.monotonic()
        deadline = None if timeout is None or before_input is None else started + timeout
        try:
            proc = await info.spawn_owned(create_ssh_subprocess(
                *args,
                config=info.config,
                stdin=(
                    asyncio.subprocess.PIPE
                    if input_bytes is not None
                    else asyncio.subprocess.DEVNULL
                ),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=info.env,
                **redaction_kwargs(redact),
            ))

            timed_out = False
            try:
                if before_input is not None:
                    await write_guarded_input(
                        info, proc, input_bytes, await self._get_lock(host), lambda: self._connections.get(host) is info,
                        before_input, deadline, functools.partial(_terminate_process_tree, proc, redact=redact),
                    )
                    input_bytes = None
                elif self._connections.get(host) is not info:
                    raise RuntimeError("SSH connection retired before command input")
                if on_output is None:
                    capture = proc.communicate(input=input_bytes)
                else:
                    from agent_procutil.streaming import communicate_progress
                    capture = communicate_progress(
                        proc, input_bytes=input_bytes, on_output=on_output,
                    )
                stdout_bytes, stderr_bytes = await capture_before_deadline(capture, deadline, timeout)
            except GuardedInputCleanupStarted:
                raise
            except (TimeoutError, asyncio.TimeoutError):
                await _terminate_process_tree(proc, redact=redact)
                stdout_bytes, stderr_bytes = (b"", b"") if deadline is not None else await proc.communicate()
                timed_out = True
            except asyncio.CancelledError:
                await _terminate_process_tree(proc, redact=redact)
                raise
            except Exception:
                await _terminate_process_tree(proc, redact=redact)
                raise
            finally:
                if proc in info.child_processes and proc.returncode is not None:
                    info.child_processes.remove(proc)

            result = CommandResult(
                stdout=stdout_bytes.decode(errors="replace").rstrip(),
                stderr=stderr_bytes.decode(errors="replace").rstrip(),
                exit_code=proc.returncode if proc.returncode is not None else -1,
                timed_out=timed_out,
            )
        except BaseException as exc:
            if not info.multiplexed and not redact:
                from .dial_log import account_of, record

                record(host, kind="direct_exec", elapsed_s=time.monotonic() - started,
                       outcome="cancelled" if isinstance(exc, asyncio.CancelledError) else "error",
                       reason=f"{type(exc).__name__}: {exc}", stderr=str(exc),
                       account=account_of(info.env))
            raise
        if not info.multiplexed and not redact:  # direct mode: each exec is a fresh dial
            from .dial_log import account_of, record

            transient = is_transient_ssh_failure(result)
            record(host, kind="direct_exec", elapsed_s=time.monotonic() - started,
                   outcome="timeout" if timed_out else "transient" if transient else "ok",
                   reason="" if not transient else (
                       f"exit {result.exit_code}: looks like a transport failure (ssh can't "
                       "tell a remote command's own exit 255 from one)"),
                   stderr=result.stderr if transient else "", account=account_of(info.env))
        return result

    async def open_stdio_channel(
        self,
        host: str,
        remote_cmd: str,
        *,
        discard_stderr: bool = False,
        required_session_forwards: Sequence[str] = (),
    ) -> asyncio.subprocess.Process:
        """Open a bidirectional stdin/stdout channel for ACP sessions.

        Returns the subprocess.Process with pipes for stdin/stdout/stderr.
        The caller owns the process lifetime. The connection is multiplexed
        over the existing ControlMaster when available.
        """
        if host not in self._connections:
            if required_session_forwards:
                raise ForwardConfirmationError()
            raise RuntimeError(
                f"No connection to {host}. Call ensure_connected() first."
            )

        info = self._connections[host]
        if required_session_forwards and (
            not info.session_forwards_confirmed
            or info.master_process is None or info.master_process.returncode is not None
            or sorted(info.port_forwards) != sorted(required_session_forwards)
        ):
            raise ForwardConfirmationError()
        args = self._mux_ssh_args(info)
        args.append(info.config.ssh_target)
        args.append(remote_cmd)

        log.debug("open_stdio_channel on %s: %s", host, remote_cmd)

        from .dial_log import Dial, account_of

        # Direct mode: opening the channel is itself a fresh connection -- one dial line
        # (its spawn; the long-lived channel's later life is the caller's).
        dial = Dial(host, "stdio_channel", account=account_of(info.env)) if not info.multiplexed else None
        with dial or contextlib.nullcontext():
            proc = await info.spawn_owned(create_ssh_subprocess(
                *args,
                config=info.config,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=(
                    asyncio.subprocess.DEVNULL
                    if discard_stderr
                    else asyncio.subprocess.PIPE
                ),
                env=info.env,
                # POSIX: give the ssh child its own session/process group so
                # teardown signals only the ssh process tree -- never the parent's
                # group. Windows uses taskkill /T against the root pid.
                limit=_STDIO_CHANNEL_LIMIT_BYTES,
            ))
            if dial is not None:
                # Only the spawn is known here: ssh hasn't connected yet, so not "ok"
                # (an auth/tunnel failure can still end the child moments later).
                dial.outcome = "spawned"

        if self._connections.get(host) is not info:
            await _terminate_process_tree(proc)
            raise RuntimeError("SSH connection retired before channel opened")
        return proc

    async def direct_stdio_command(
        self,
        host: str,
        remote_cmd: str,
        *,
        port_forwards: Sequence[str] = (),
        cwd: str | os.PathLike[str] | None = None,
        broker_python: str | None = None,
    ) -> tuple[list[str], dict[str, str] | None]:
        """Argv and env for a self-contained stdio SSH client owned elsewhere.

        Unlike :meth:`open_stdio_channel`, nothing is spawned or tracked here:
        the command never rides this manager's ControlMaster, so a separate
        owner such as a session host keeps it alive across
        :meth:`disconnect_all`. ``remote_cmd`` follows the destination after
        ``--``, so OpenSSH never reads it as client options, and
        ``RemoteCommand=none`` overrides a profile ``RemoteCommand``. The
        owner must spawn the command in ``cwd`` (default: the current
        directory at this call): every ``ssh -G`` check runs there, so
        relative paths in the command line or configuration name the same
        files when the client starts.

        ``port_forwards`` is deliberately narrow: each must be a loopback TCP
        remote forward, ``-R [bind:]port:host:port`` with an optional
        ``127.0.0.1``/``[::1]`` bind, a ``127.0.0.1``/``[::1]`` host and
        explicit ports 1..65535. Local, dynamic, socket-path, wildcard or
        non-loopback forwards and port 0 raise ``ValueError``. The client owns
        exactly these forwards; a far-side port named by the connection's
        configured remote forwards (``info.port_forwards``) is reserved for ssh
        invocations this manager spawns, so a request for it, or a repeated
        request, raises ``ValueError``.

        On POSIX, proxy routes are kept exactly as configured. Each
        ``ProxyJump`` hop, nested ones included, is resolved with
        ``ssh -G``, and a hop whose ``ControlPath`` lies in this manager's
        private socket directory raises ``ValueError``: it would ride a
        ControlMaster that :meth:`disconnect_all` closes. A ``ProxyCommand``
        body is not parsed (see :mod:`ssh_manager.self_contained_launch`). On
        Windows a route through a ``ProxyCommand`` or ``ProxyJump`` needs a
        proxy broker owned by the launching process. With ``broker_python``
        (an interpreter that can import ``ssh_manager``) the command runs the
        brokered helper (:mod:`ssh_manager.brokered_launch`), which launches
        the verified client behind a broker it owns for the client's
        lifetime; without it such a route raises
        :class:`~ssh_manager.self_contained_launch.ProxiedRouteUnsupportedError`
        (a ``ValueError``). ``proxy_command="none"`` disables a profile route,
        and ``broker_python`` is ignored for any route that needs no broker.
        The final command line is checked against the configuration OpenSSH
        resolves for it (``ssh -G``): missing requested forwards,
        multiplexing, or a launch that cannot be prepared or resolved raises
        ``ValueError`` without echoing configuration values.

        Forwards the configuration declares (profile, ``Include`` or
        ``Match``) keep their usual best-effort semantics: the client neither
        owns nor guarantees them. They are resolved without the requested
        forwards, and a declared remote forward on a requested far-side port
        -- identical to the request or not, whatever its bind address or
        spelling -- raises ``ValueError``.
        Without them, ``ExitOnForwardFailure`` ends the client when any
        requested forward cannot be established, so it never runs without
        one; it exits with status 255 after logging the refusal at ``FATAL``
        (raised from a profile's ``QUIET``), which
        :func:`~ssh_manager.forward_failure.failed_requested_forwards` reads
        back from its stderr. With them, the forward-failure setting is left to the
        configuration, so a requested forward that fails to bind surfaces
        later (for example as a failed credential request), not at launch. A
        configuration that clears all forwarding is kept for a client that
        requests none and refused otherwise. See
        :func:`~ssh_manager.forward_ownership.plan_forwarding`.
        """
        info = self._connections.get(host)
        if info is None:
            raise RuntimeError(
                f"No connection to {host}. Call ensure_connected() first."
            )
        # Checks the requests against the connection's reserved ports; the
        # launch adds them only after resolving the profile's own forwards.
        owned_forward_args(host, info.port_forwards, port_forwards)
        config = info.config
        args = self._base_ssh_args(config)
        # A profile RemoteCommand would make OpenSSH refuse ``remote_cmd``.
        args[1:1] = [*MULTIPLEX_OFF_OPTIONS, "-o", "RemoteCommand=none"]
        args.extend(["--", config.ssh_target, remote_cmd])
        return await self_contained_launch(
            host, args, config, info.env, port_forwards,
            socket_dir=self._platform.socket_dir, cwd=cwd,
            broker_python=broker_python,
        )

    async def close_stdio_channel(
        self,
        host: str,
        proc: asyncio.subprocess.Process,
        *,
        grace: float = 2.0,
    ) -> None:
        """Close a stdio channel by EOF, then reap its isolated SSH tree."""
        await hangup_stdio(proc, grace, terminate_ssh_process_tree)
        info = self._connections.get(host)
        if proc.returncode is not None and info is not None and proc in info.child_processes:
            info.child_processes.remove(proc)

    async def acquire_carrier(
        self,
        host: str,
        remote_command: str,
        **options: Any,
    ) -> CarrierLease:
        """Acquire the one persistent carrier for this connection identity.

        ``ensure_connected`` remains the authority for SSH configuration. The
        carrier registry is keyed by its complete normalized identity so two
        aliases resolving to the same connection cannot race up duplicate
        long-lived SSH processes.
        """
        info = self._connections.get(host)
        if info is None:
            raise RuntimeError(
                f"No connection to {host}. Call ensure_connected() first."
            )
        identity = _carrier_transport_identity(info)
        process_hosts: dict[int, str] = {}

        async def _open() -> asyncio.subprocess.Process:
            active_host = next(
                (
                    candidate
                    for candidate, connection in self._connections.items()
                    if _carrier_transport_identity(connection) == identity
                ),
                None,
            )
            if active_host is None:
                raise RuntimeError(
                    "no active SSH connection for carrier identity"
                )
            process = await self.open_stdio_channel(
                active_host,
                remote_command,
                discard_stderr=False,
            )
            process_hosts[id(process)] = active_host
            self._carrier_hosts[identity] = active_host
            return process

        async def _close(proc: asyncio.subprocess.Process) -> None:
            active_host = process_hosts.pop(id(proc), None)
            if self._carrier_hosts.get(identity) == active_host:
                self._carrier_hosts.pop(identity, None)
            if active_host is not None:
                await self.close_stdio_channel(active_host, proc)
            elif proc.returncode is None:
                await _terminate_process_tree(proc)

        def _new_carrier() -> PersistentCarrier:
            # asyncio's Process satisfies the carrier's process protocol at
            # runtime; its read-only ``returncode`` property is not a settable
            # protocol attribute, and the closer receives what the opener made.
            return PersistentCarrier(
                identity,
                remote_command,
                cast("Callable[[], Awaitable[_Process]]", _open),
                cast("Callable[[_Process], Awaitable[None]]", _close),
                on_retired=self._carrier_retired,
                **options,
            )

        async with self._carrier_lock:
            carrier = self._carriers.get(identity)
            if carrier is not None and carrier.retired:
                self._carriers.pop(identity, None)
                carrier = None
            if carrier is None:
                carrier = _new_carrier()
                self._carriers[identity] = carrier
            elif carrier.remote_command != remote_command:
                raise RuntimeError(
                    "connection identity already has a different carrier endpoint"
                )

        try:
            return await carrier.acquire()
        except CarrierUnavailable:
            if not carrier.retired:
                raise
            async with self._carrier_lock:
                replacement = self._carriers.get(identity)
                if replacement is carrier or replacement is None or replacement.retired:
                    if self._carriers.get(identity) is carrier:
                        self._carriers.pop(identity, None)
                        self._carrier_hosts.pop(identity, None)
                    replacement = _new_carrier()
                    self._carriers[identity] = replacement
                elif replacement.remote_command != remote_command:
                    raise RuntimeError(
                        "connection identity already has a different carrier endpoint"
                    )
            return await replacement.acquire()
        except Exception:
            async with self._carrier_lock:
                if self._carriers.get(identity) is carrier:
                    self._carriers.pop(identity, None)
            await carrier.close()
            raise

    def _carrier_retired(
        self,
        identity: str,
        carrier: PersistentCarrier,
    ) -> None:
        if self._carriers.get(identity) is carrier:
            self._carriers.pop(identity, None)

    def carrier_diagnostics(self) -> dict[str, Any]:
        """Return aggregate carrier health/counts without identities or payloads."""
        snapshots = [carrier.diagnostics() for carrier in self._carriers.values()]
        return {
            "total": len(snapshots),
            "healthy": sum(item["state"] == "healthy" for item in snapshots),
            "degraded": sum(item["state"] == "degraded" for item in snapshots),
            "logical_clients": sum(item["logical_clients"] for item in snapshots),
            "active_requests": sum(item["active_requests"] for item in snapshots),
            "active_subscriptions": sum(
                item["active_subscriptions"] for item in snapshots
            ),
            "queued_frames": sum(item["queued_frames"] for item in snapshots),
            "buffered_bytes": sum(
                item["queued_bytes"] + item["buffered_event_bytes"]
                for item in snapshots
            ),
        }

    @policy_exit("close")
    async def disconnect(self, host: str, *, redact_diagnostics: Policy = False, require_exit: bool = False) -> None:
        """Disconnect a host; require_exit retains a quiesced direct connection until reap."""
        lock = await self._get_lock(host)
        async with lock:
            if require_exit or host in self._direct_retirement.pending:
                await self._finish_direct_disconnect_unlocked(host, redact_diagnostics)
            else:
                await self._disconnect_unlocked(host, redact=redact_diagnostics)

    async def _finish_direct_disconnect_unlocked(self, host: str, redact: Policy) -> None:
        await self._direct_retirement.disconnect(
            host, self._connections, self._carriers, functools.partial(_terminate_process_tree, redact=redact),
        )

    async def _disconnect_unlocked(self, host: str, *, redact: Policy = False) -> None:
        """Disconnect without acquiring the lock (caller holds it)."""
        if host not in self._connections:
            return

        info = self._connections.pop(host)
        redact = HostPolicy(self, host, redact)
        carrier_identity = _carrier_transport_identity(info)
        carrier = self._carriers.get(carrier_identity)
        if carrier is not None:
            identity_remains = any(
                _carrier_transport_identity(connection) == carrier_identity
                for connection in self._connections.values()
            )
            if identity_remains:
                if self._carrier_hosts.get(carrier_identity) == host:
                    await carrier.invalidate_transport(
                        "carrier SSH alias disconnected"
                    )
            else:
                await carrier.close()

        for child in list(info.child_processes):
            if child.returncode is None:
                await _terminate_process_tree(child, redact=redact)
            if child in info.child_processes:
                info.child_processes.remove(child)

        if info.multiplexed and info.socket_path.exists():
            # Gracefully close the ControlMaster via -O exit
            args = self._base_ssh_args(info.config)
            args.extend([
                "-o", f"ControlPath={info.socket_path}",
                "-O", "exit",
                info.config.ssh_target,
            ])
            try:
                proc = await create_ssh_subprocess(
                    *args,
                    config=info.config,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                    env=info.env,
                    **redaction_kwargs(redact),
                )
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except (TimeoutError, asyncio.TimeoutError) as e:
                await _terminate_process_tree(proc, redact=redact)
                log.warning("Graceful disconnect failed for %s: %s",
                            shown(redact, host), shown(redact, e))
            except OSError as e:
                log.warning("Graceful disconnect failed for %s: %s",
                            shown(redact, host), shown(redact, e))

        # Kill master process if still running
        if info.master_process and info.master_process.returncode is None:
            await _terminate_process_tree(info.master_process, redact=redact)

        # Clean up stale socket
        if info.socket_path.exists():
            try:
                info.socket_path.unlink()
            except OSError:
                pass

        log.info("Disconnected from %s", shown(redact, host))

    def list_connections(self) -> list[ConnectionInfo]:
        """List all active connections."""
        return list(self._connections.values())

    async def disconnect_all(self) -> None:
        """Disconnect all hosts. Use during shutdown."""
        hosts = tuple(dict.fromkeys((*self._connections, *self._direct_retirement.pending)))
        for host in hosts:
            await self.disconnect(host)
