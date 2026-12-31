"""LocalForward -- a dedicated ``ssh -N -L <local>:127.0.0.1:<remote>`` process.

Makes a **remote loopback endpoint** (a Session Host running on a machine-mesh
box or inside a CodeSpace) look local, so the agent-bridge frontend always dials
``127.0.0.1:<local_port>`` and speaks the seq/ack protocol -- there is no
per-boundary transport in the ACP hot path (see the ``codespace-dispatch-
reliability`` effort's "one Session Host, two seams, one client").

This is deliberately a **dedicated forwarding process**, not a ControlMaster
``-O forward``:

* On Windows ssh-manager runs in DIRECT mode with **no** persistent master
  process to carry a forward, so an ``-O forward`` has nowhere to live.
* Even on POSIX a dedicated ``ssh -N -L`` process is boundary-uniform and cleanly
  **cancel / re-establish**-able -- which is exactly what the reattach driver's
  ``refresh_endpoint()`` needs after a transport drop.

The near end binds **loopback only** (``127.0.0.1``), so the forwarded endpoint is
never exposed off-box. The forward reuses the same :class:`SSHConfig` the
ConnectionManager uses (including a CodeSpace's ``gh cs ssh`` ``ProxyCommand`` via
its ``-F`` config file), so a CodeSpace forward is just ``ssh -F <cfg> <host>
-N -L ...`` over the gh tunnel.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import socket

from .config_sources import SSHConfig
from .local_endpoint import _SocketLease
from .process import terminate_ssh_process_tree
from .proxy import create_ssh_subprocess, redaction_kwargs, ssh_process_env
from .redaction import RedactedSSHConnectionError, await_task, redacted_body, redacted_exit

log = logging.getLogger("ssh-manager.forward")


def pick_free_local_port() -> int:
    """Return a free loopback TCP port the OS is willing to hand out.

    Binding ``127.0.0.1:0`` lets the OS choose an ephemeral port that is **not**
    in a reserved/excluded range (on Windows, Hyper-V/WinNAT reserve blocks that
    the OS then refuses to bind -- ``netsh int ipv4 show excludedportrange``).
    Letting the kernel pick sidesteps that class of failure entirely.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


_NO_CONTROL_MASTER = (
    "-o", "ControlMaster=no",
    "-o", "ControlPath=none",
    "-o", "ControlPersist=no",
)
_FORWARD_DECIDED_OPTIONS = frozenset(
    {"controlmaster", "controlpath", "controlpersist", "exitonforwardfailure"},
)


def build_forward_ssh_args(
    config: SSHConfig,
    local_port: int | None,
    remote_port: int | None,
    *,
    remote_host: str = "127.0.0.1",
    reverse_forwards: list[str] | None = None,
    extra_options: dict[str, str] | None = None,
    exit_on_forward_failure: bool | None = None,
    _unix_lease: _SocketLease | None = None,
) -> list[str]:
    """Build the ``ssh -N`` argv for a dedicated forward process.

    Mirrors :meth:`ConnectionManager._base_ssh_args` (``-F``/``-p``/``-i`` +
    keepalive/batch options) and appends ``-N`` (no remote command -- just hold
    the forward). When ``local_port`` is set, appends a loopback ``-L`` forward.
    When ``local_port`` is ``None``, builds a reverse-only argv from
    ``reverse_forwards``.

    ``ExitOnForwardFailure=yes`` makes ssh exit immediately if a local port
    cannot be bound, so the caller can retry with a fresh port instead of
    hanging on a half-open forward. By default it is set only for a pure
    ``-L`` forward; ``exit_on_forward_failure`` overrides that, e.g. for a
    reverse-only relay channel, where a failed remote bind must end the
    process so its supervisor re-establishes it.

    ``reverse_forwards`` are additional ``-R`` specs (e.g. the credential-relay
    port ``"51234:127.0.0.1:51234"``) carried on the *same* persistent process,
    so a detached far-side Session Host that outlives its launch channel keeps a
    live relay for the whole session -- and a ``refresh()`` brings both the ``-L``
    endpoint and the ``-R`` relay back together after a transport drop.
    """
    if _unix_lease is not None and local_port is not None:
        raise ValueError("local socket and local port are mutually exclusive")
    local_forward = local_port is not None or _unix_lease is not None
    if not local_forward and not reverse_forwards:
        raise ValueError("at least one local or reverse forward is required")
    if local_forward and remote_port is None:
        raise ValueError("remote_port is required for a local forward")

    args = ["ssh"]
    if config.config_file:
        args += ["-F", config.config_file]
    if config.port:
        args += ["-p", str(config.port)]
    if config.identity_file:
        args += ["-i", config.identity_file]
    args += [
        "-o", "ConnectTimeout=15",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-o", "BatchMode=yes",
        # Never multiplexed: a user's ``ControlMaster auto`` in ssh_config would
        # otherwise make this process a master (or a client of someone else's)
        # and tie the forward's lifetime to a shared socket. Per ssh_config(5),
        # "for each parameter, the first obtained value will be used", and
        # command-line ``-o`` options are obtained before any configuration
        # file (``-F`` included), so these leading values win. Caller-supplied
        # control/mux options (``config.extra_options`` and ``extra_options``)
        # are filtered out below, so no later ``-o`` can contradict them.
        *_NO_CONTROL_MASTER,
        "-T",  # no PTY
        "-N",  # no remote command -- forward only
    ]
    # ExitOnForwardFailure makes ssh exit fast if a forward can't bind so the
    # caller can retry on a fresh local port. By default enable it only for a
    # pure ``-L`` forward: with a ``-R`` relay present, a remote bind collision
    # (relay port already forwarded by another connection) must NOT tear down
    # the ``-L`` endpoint too -- the endpoint's own TCP-accept probe is the
    # readiness gate. The value is always explicit: ssh keeps the first value
    # it sees, and command-line options beat the ``-F`` config file, so neither
    # a generated config nor an option map can override the per-shape choice.
    if exit_on_forward_failure is None:
        exit_on_forward_failure = local_forward and not reverse_forwards
    args += ["-o", f"ExitOnForwardFailure={'yes' if exit_on_forward_failure else 'no'}"]
    decided = _FORWARD_DECIDED_OPTIONS
    if _unix_lease is not None:
        _unix_lease.check_directory()
        decided |= {
            "streamlocalbindmask", "streamlocalbindunlink", "forkafterauthentication", "ignoreunknown",
        }
        args += [
            "-o", "StreamLocalBindMask=0177", "-o", "StreamLocalBindUnlink=no",
            # IgnoreUnknown predates Unix forwarding; older clients can't
            # background from profile config and ignore only this newer knob.
            "-o", "IgnoreUnknown=ForkAfterAuthentication", "-o", "ForkAfterAuthentication=no",
        ]
    for key, val in [*config.extra_options.items(), *(extra_options or {}).items()]:
        # Control and per-shape forward options are decided above.
        if key.lower() in decided:
            continue
        args += ["-o", f"{key}={val}"]
    if local_port is not None:
        args += ["-L", f"127.0.0.1:{local_port}:{remote_host}:{remote_port}"]
    elif _unix_lease is not None:
        args += ["-L", f"{_unix_lease.path}:{remote_host}:{remote_port}"]
    for spec in reverse_forwards or []:
        args += ["-R", spec]
    args.append(config.ssh_target)
    return args


def build_remote_exec_args(
    config: SSHConfig,
    command: str,
    *,
    reverse_forwards: list[str] | None = None,
    pty: bool = False,
    connect_timeout: float = 15.0,
) -> list[str]:
    """Build an ``ssh`` argv that runs a one-shot remote ``command`` over a
    fresh, non-multiplexed connection.

    Used for far-side health probes (e.g. "is the CodeSpace-side relay listen
    port accepting connections?") from code paths that hold only an
    :class:`SSHConfig` and no live multiplexed connection -- notably the
    daemon-restart relay reconstruction. Mirrors the base ``-F``/``-p``/``-i`` +
    keepalive/batch options of :func:`build_forward_ssh_args` but appends a
    remote command instead of ``-N``, and never multiplexes over a
    ControlMaster (so the probe's lifetime is independent of any shared master).
    ``reverse_forwards`` are ``-R`` specs carried by the same process for the
    full remote-command lifetime. A requested reverse forward is a required
    launch dependency, so ``ExitOnForwardFailure=yes`` fails before the remote
    command starts when its far-side bind cannot be established.

    ``pty=True`` requests a real PTY (``-t`` instead of the default ``-T``/no-
    PTY) -- needed when the remote command itself attaches an interactive
    terminal session (e.g. a venue's `copilot` verb attaching a tmux session),
    as opposed to a one-shot probe/health-check command.
    """
    args = ["ssh"]
    if config.config_file:
        args += ["-F", config.config_file]
    if config.port:
        args += ["-p", str(config.port)]
    if config.identity_file:
        args += ["-i", config.identity_file]
    args += [
        "-o", f"ConnectTimeout={max(1, math.ceil(connect_timeout))}",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-o", "BatchMode=yes",
        # Never multiplexed: a user's ``ControlMaster auto`` in ssh_config would
        # otherwise route this one-shot exec through a shared ControlMaster.
        # Command-line ``-o`` options precede any config file (``-F`` included),
        # and ``config.extra_options`` filters out control/mux keys below, so
        # these leading values win.
        *_NO_CONTROL_MASTER,
        "-t" if pty else "-T",
    ]
    for key, val in config.extra_options.items():
        if key.lower() in (
            "controlmaster",
            "controlpath",
            "controlpersist",
            "exitonforwardfailure",
        ):
            continue
        args += ["-o", f"{key}={val}"]
    if reverse_forwards:
        args += ["-o", "ExitOnForwardFailure=yes"]
    for spec in reverse_forwards or []:
        args += ["-R", spec]
    args.append(config.ssh_target)
    args.append(command)
    return args


class LocalForward:
    """A dedicated ``ssh -N -L`` process forwarding a remote loopback port.

    ``establish()`` picks a free local port (unless one is fixed), spawns the
    forward, and waits until the local end accepts connections. ``cancel()``
    tears the process down. ``refresh()`` (cancel + re-establish, reusing the
    same local port when possible) is the ``refresh_endpoint()`` primitive the
    reattach driver calls after a transport drop.

    ``redact_diagnostics`` (default off) keeps its log records and every
    exception leaving ``establish``/``refresh``/``cancel`` value-free: no ssh
    argv, destination, remote host or stderr, only attempt counts and
    local/remote ports (see :mod:`ssh_manager.redaction`).
    """

    def __init__(
        self,
        config: SSHConfig,
        remote_port: int,
        *,
        local_port: int | None = None,
        remote_host: str = "127.0.0.1",
        reverse_forwards: list[str] | None = None,
        extra_options: dict[str, str] | None = None,
        ready_timeout: float = 40.0,
        connect_probe_interval: float = 0.25,
        redact_diagnostics: bool = False,
        require_job: bool = False,
    ) -> None:
        if require_job and os.name != "nt":
            raise ValueError("Forward Job custody requires Windows")
        self._config = config
        self._require_job = require_job
        self._redact = bool(redact_diagnostics)
        self._remote_port = int(remote_port)
        self._remote_host = remote_host
        self._reverse_forwards = list(reverse_forwards or [])
        self._extra_options = dict(extra_options or {})
        self._ready_timeout = ready_timeout
        self._probe_interval = connect_probe_interval
        self._fixed_local_port = int(local_port) if local_port else None
        self.local_port: int | None = self._fixed_local_port
        self._proc: asyncio.subprocess.Process | None = None

    @property
    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def single_job_process_id(self) -> int | None:
        if self._require_job and self._proc is not None and self._proc.returncode is None:
            return self._proc.pid
        return None

    @redacted_exit("local forward establish")
    async def establish(self) -> int:
        """Spawn the forward and wait until the local port accepts. Returns it.

        Retries a couple of times on a fresh port if the chosen local port loses
        a race (``ExitOnForwardFailure`` makes that a fast, clean ssh exit).
        Raises :class:`ConnectionError` if the forward never comes up.
        """
        attempts = 1 if self._fixed_local_port else 3
        last_err: str = ""
        for attempt in range(1, attempts + 1):
            port = self._fixed_local_port or pick_free_local_port()
            args = build_forward_ssh_args(
                self._config, port, self._remote_port,
                remote_host=self._remote_host,
                reverse_forwards=self._reverse_forwards,
                extra_options=self._extra_options,
            )
            log.debug("Establishing local forward (attempt %d): %s",
                      attempt, "<redacted>" if self._redact else " ".join(args))
            proc = await create_ssh_subprocess(
                *args,
                config=self._config,
                env=ssh_process_env(self._config),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **({"require_job": True, "single_job_only": True} if self._require_job else {}),
                **redaction_kwargs(self._redact),
            )
            self._proc = proc
            self.local_port = port
            try:
                ready = await self._wait_ready(proc, port)
                if ready:
                    log.info("Local forward up: 127.0.0.1:%d -> %s:%d", port,
                             "<redacted>" if self._redact else self._remote_host,
                             self._remote_port)
                    return port
                # Failed -- collect stderr, tear down, maybe retry a fresh port.
                last_err = await self._drain_stderr(proc)
            except BaseException:
                # Cancellation (or any error) while waiting must not leak the
                # ssh child; shield the kill so it survives the cancel, and only
                # clear our handle if it still points at this proc.
                await await_task(
                    self._redact, "local forward teardown",
                    asyncio.ensure_future(redacted_body(
                        self._redact, "local forward teardown", lambda: self._kill(proc),
                    )), log,
                )
                if self._proc is proc:
                    self._proc = None
                raise
            await self._kill(proc)
            if self._proc is proc:
                self._proc = None
        if self._redact:
            raise RedactedSSHConnectionError(
                "local forward establish", "ConnectionError",
                detail=(
                    f"local forward to remote port {self._remote_port} did not come up "
                    f"({'ssh error output withheld' if last_err else 'timeout'})"
                ),
            )
        raise ConnectionError(
            f"local forward to {self._config.ssh_target} "
            f"({self._remote_host}:{self._remote_port}) did not come up: "
            f"{last_err or 'timeout'}"
        )

    @redacted_exit("local forward refresh")
    async def refresh(self) -> int:
        """Re-establish the forward after a transport drop (``refresh_endpoint``).

        Cancels any existing process and brings a new one up. Reuses the prior
        local port so a caller/index that cached it stays valid.
        """
        if self._proc is not None:
            await self._kill(self._proc)
            self._proc = None
        if self.local_port and self._fixed_local_port is None:
            # Pin to the previously-advertised port so cached endpoints resolve.
            self._fixed_local_port = self.local_port
        return await self.establish()

    @redacted_exit("local forward cancel")
    async def cancel(self) -> None:
        """Tear down the forward process (idempotent)."""
        if self._proc is not None:
            await self._kill(self._proc)
            self._proc = None

    async def _wait_ready(
        self, proc: asyncio.subprocess.Process, port: int,
    ) -> bool:
        """Poll until the local port accepts a TCP connection or ssh exits."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._ready_timeout
        while loop.time() < deadline:
            if proc.returncode is not None:
                return False  # ssh exited before the forward came up
            if await self._port_accepts(port):
                return True
            await asyncio.sleep(self._probe_interval)
        return False

    @staticmethod
    async def _port_accepts(port: int) -> bool:
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port), timeout=1.0,
            )
        except (OSError, asyncio.TimeoutError):
            return False
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
        return True

    @staticmethod
    async def _drain_stderr(proc: asyncio.subprocess.Process) -> str:
        if proc.stderr is None:
            return ""
        try:
            raw = await asyncio.wait_for(proc.stderr.read(4096), timeout=2.0)
        except (asyncio.TimeoutError, OSError):
            return ""
        return raw.decode(errors="replace").strip()

    @staticmethod
    async def _kill(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        await terminate_ssh_process_tree(proc)
