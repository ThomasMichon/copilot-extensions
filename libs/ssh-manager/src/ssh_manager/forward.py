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
import socket
import subprocess
from collections.abc import Sequence
from dataclasses import replace
from typing import NoReturn

from .config_sources import SSHConfig, SSHProfileResolutionError, resolve_effective_config
from .frozen_profile import (
    PROXY_KEYWORDS,
    SSHProfileForwardingError,
    UnsupportedSSHPlatformError,
    UnsupportedSSHRouteError,
    freeze_ssh_config,
    is_frozen_config,
    require_frozen_argv,
)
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
#: Options an exact forward forces off ahead of its profile: none of them can
#: then forward the agent or X11 or run a local command.
EXACT_CHANNEL_OPTIONS = {
    "ForwardAgent": "no",
    "ForwardX11": "no",
    "ForwardX11Trusted": "no",
    "PermitLocalCommand": "no",
}
_EXACT_CHANNEL_KEYS = frozenset(key.casefold() for key in EXACT_CHANNEL_OPTIONS)
#: Effective values an exact forward must run with (``ssh -G``, lowercased);
#: ``_EXACT_IF_PRESENT`` keys are absent from clients that predate them or,
#: for ``controlpath``, when it is ``none``.
_EXACT_REQUIRED = {
    "controlmaster": frozenset({"false", "no"}),
    **{key: frozenset({"no"}) for key in _EXACT_CHANNEL_KEYS},
}
_EXACT_IF_PRESENT = {
    "controlpath": frozenset({"none"}),
    "controlpersist": frozenset({"no", "false"}),
    "forkafterauthentication": frozenset({"no"}),
}
#: How long the ``exact_forwards`` check may spend resolving ``ssh -G``.
EXACT_FORWARDS_RESOLVE_TIMEOUT = 15.0


def forwards_only_one_local(resolved: Sequence[tuple[str, str]]) -> bool:
    """Whether a resolved ``ssh -G`` configuration forwards exactly one ``-L``.

    ``resolved`` is :func:`~.config_sources.resolve_effective_config`'s reply
    for a forward process's complete argv. OpenSSH merges every
    ``LocalForward``/``RemoteForward``/``DynamicForward`` from the user's
    configuration with the command line's (dropping exact duplicates), so the
    argv's single ``-L`` must be the only forward listed: no remote or dynamic
    forward, no tunnel device, and no ``ClearAllForwardings`` (which would
    clear that ``-L`` too).
    """
    keys = [key for key, _value in resolved]
    values = dict(resolved)
    return (
        keys.count("localforward") == 1
        and "remoteforward" not in keys
        and "dynamicforward" not in keys
        and values.get("clearallforwardings", "no") == "no"
        and values.get("tunnel", "false") in ("false", "no")
    )


def _routes_directly(resolved: Sequence[tuple[str, str]]) -> bool:
    values = dict(resolved)
    return all(values.get(key, "none").casefold() == "none" for key in PROXY_KEYWORDS)


def _stays_in_foreground(resolved: Sequence[tuple[str, str]]) -> bool:
    """Whether a resolved forward runs unshared, in the foreground, channel-free.

    No master, shared control socket or persisted connection, no fork after
    authentication, and no agent or X11 forwarding or local command
    (:data:`EXACT_CHANNEL_OPTIONS`), as
    :mod:`~ssh_manager.forward_ownership` requires of its clients.
    """
    values = {key: value.casefold() for key, value in resolved}
    return all(values.get(key) in allowed for key, allowed in _EXACT_REQUIRED.items()) and all(
        values[key] in allowed for key, allowed in _EXACT_IF_PRESENT.items() if key in values
    )


def _with_exact_channel_options(config: SSHConfig) -> SSHConfig:
    """``config`` with :data:`EXACT_CHANNEL_OPTIONS` first and no other spelling of them."""
    return replace(config, extra_options={
        **EXACT_CHANNEL_OPTIONS,
        **{
            key: value for key, value in config.extra_options.items()
            if key.casefold() not in _EXACT_CHANNEL_KEYS
        },
    })


def build_forward_ssh_args(
    config: SSHConfig,
    local_port: int | None,
    remote_port: int | None,
    *,
    remote_host: str = "127.0.0.1",
    reverse_forwards: list[str] | None = None,
    extra_options: dict[str, str] | None = None,
    exit_on_forward_failure: bool | None = None,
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
    if local_port is None and not reverse_forwards:
        raise ValueError("at least one local or reverse forward is required")
    if local_port is not None and remote_port is None:
        raise ValueError("remote_port is required when local_port is set")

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
        exit_on_forward_failure = local_port is not None and not reverse_forwards
    args += ["-o", f"ExitOnForwardFailure={'yes' if exit_on_forward_failure else 'no'}"]
    for key, val in [*config.extra_options.items(), *(extra_options or {}).items()]:
        # Control and per-shape forward options are decided above.
        if key.lower() in _FORWARD_DECIDED_OPTIONS:
            continue
        args += ["-o", f"{key}={val}"]
    if local_port is not None:
        args += ["-L", f"127.0.0.1:{local_port}:{remote_host}:{remote_port}"]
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


async def prepare_exact_forward(
    config: SSHConfig, *, redact_diagnostics: bool = False,
) -> SSHConfig:
    """``config`` frozen and vetted for an exact local forward, before any port is known.

    For callers that must refuse a profile before committing to the remote
    end the forward will reach (see :meth:`LocalForward.prepare`). The
    returned config is marked frozen; an ``exact_forwards`` forward built
    from it runs that same file and checks each attempt again.
    """
    return await LocalForward(
        config, 1, redact_diagnostics=redact_diagnostics, exact_forwards=True,
    ).prepare()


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

    ``exact_forwards`` (default off) makes every attempt first resolve its
    argv with ``ssh -G`` and refuse to spawn unless the requested ``-L`` is
    the only forwarding OpenSSH would set up (see
    :func:`forwards_only_one_local`): a ``RemoteForward``, ``DynamicForward``
    or extra ``LocalForward`` from the user's ssh configuration never rides
    the process. The same check refuses a resolved view that would share or
    persist a control connection, fork into the background
    (``ForkAfterAuthentication``) or forward the agent or X11 or run a local
    command; :data:`EXACT_CHANNEL_OPTIONS` are forced off ahead of the
    profile, and other spellings of them are dropped from ``extra_options``.
    It takes no ``reverse_forwards``. The config is frozen once
    first (:func:`~.frozen_profile.freeze_ssh_config`), or taken as it is
    when :func:`prepare_exact_forward` already froze it, and every attempt,
    its check included, runs that private ``-F`` copy: OpenSSH evaluates nothing
    again when the process starts (no ``Match exec``, ``Include`` or edited
    profile), and a route through a ``ProxyJump``/``ProxyCommand`` hop, whose
    own ``ssh`` client would read the profile again, is refused. The final
    command line, ``extra_options`` included, must still hold that profile
    (:func:`~.frozen_profile.require_frozen_argv`): a proxy, ``Match``,
    ``Include``, tunnel device or second ``-F`` added there is refused before
    the check. Exact forwards are refused on Windows until the frozen store
    is ACL-checked.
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
        exact_forwards: bool = False,
    ) -> None:
        if exact_forwards and reverse_forwards:
            raise ValueError("an exact local forward carries no reverse forwards")
        self._exact_forwards = bool(exact_forwards)
        self._config = config
        #: The frozen config an exact forward runs, once frozen (see establish).
        self._frozen: SSHConfig | None = None
        self._redact = bool(redact_diagnostics)
        self._remote_port = int(remote_port)
        self._remote_host = remote_host
        self._reverse_forwards = list(reverse_forwards or [])
        self._extra_options = {
            key: value for key, value in (extra_options or {}).items()
            if not (exact_forwards and key.casefold() in _EXACT_CHANNEL_KEYS)
        }
        self._ready_timeout = ready_timeout
        self._probe_interval = connect_probe_interval
        self._fixed_local_port = int(local_port) if local_port else None
        self.local_port: int | None = self._fixed_local_port
        self._proc: asyncio.subprocess.Process | None = None

    @property
    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @redacted_exit("local forward establish")
    async def establish(self) -> int:
        """Spawn the forward and wait until the local port accepts. Returns it.

        Retries a couple of times on a fresh port if the chosen local port loses
        a race (``ExitOnForwardFailure`` makes that a fast, clean ssh exit).
        Raises :class:`ConnectionError` if the forward never comes up.
        """
        config = await self._frozen_config() if self._exact_forwards else self._config
        attempts = 1 if self._fixed_local_port else 3
        last_err: str = ""
        for attempt in range(1, attempts + 1):
            port = self._fixed_local_port or pick_free_local_port()
            args = build_forward_ssh_args(
                config, port, self._remote_port,
                remote_host=self._remote_host,
                reverse_forwards=self._reverse_forwards,
                extra_options=self._extra_options,
            )
            log.debug("Establishing local forward (attempt %d): %s",
                      attempt, "<redacted>" if self._redact else " ".join(args))
            if self._exact_forwards:
                await self._require_exact_forwards(args, config)
            proc = await create_ssh_subprocess(
                *args,
                config=config,
                env=ssh_process_env(config),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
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

    async def _frozen_config(self) -> SSHConfig:
        """The exact forward's config, frozen once and reused by ``refresh``.

        A config already marked frozen (:func:`prepare_exact_forward`) is used
        as it is; every attempt's check still vets what it runs. Otherwise
        the config, :data:`EXACT_CHANNEL_OPTIONS` first, is frozen here.
        Refuses, value-free and outside any handler, a profile routed through
        a proxy or tunnel device, one that adds forwarding, or one that cannot
        be resolved or stored privately; nothing is cached on failure.
        """
        if self._frozen is not None:
            return self._frozen
        if is_frozen_config(self._config):
            self._frozen = self._config
            return self._frozen
        try:
            self._frozen = await asyncio.to_thread(
                freeze_ssh_config, _with_exact_channel_options(self._config),
                timeout=EXACT_FORWARDS_RESOLVE_TIMEOUT,
            )
            return self._frozen
        except UnsupportedSSHPlatformError:
            detail = (
                "exact local forwards are unsupported on Windows until the frozen "
                "ssh profile store is ACL-checked"
            )
        except UnsupportedSSHRouteError:
            detail = (
                "the ssh configuration routes through a proxy or tunnel, which an "
                "exact local forward does not support"
            )
        except SSHProfileForwardingError:
            detail = "the ssh configuration adds forwarding beyond the requested local forward"
        except (SSHProfileResolutionError, OSError, ValueError, subprocess.SubprocessError):
            detail = "could not resolve the local forward's ssh configuration"
        # Raised outside the handler: ssh -G's stderr and OS errors can name
        # the destination or local paths.
        self._raise_refusal(detail)

    def _raise_refusal(self, detail: str) -> NoReturn:
        if self._redact:
            raise RedactedSSHConnectionError(
                "local forward establish", "ConnectionError", detail=detail,
            )
        raise ConnectionError(detail)

    async def _require_exact_forwards(self, args: list[str], config: SSHConfig) -> None:
        """Refuse unless ``args`` would forward exactly the requested ``-L``.

        The final command line (``extra_options`` included) must first hold
        the frozen profile (:func:`~.frozen_profile.require_frozen_argv`), and
        its resolved view must route directly, with no proxy, and stay in the
        foreground without a shared connection or another channel.
        """
        try:
            require_frozen_argv(args, config)
            routed = False
        except UnsupportedSSHRouteError:
            routed = True
        if routed:
            # Raised outside the handler, like every refusal here.
            self._raise_refusal(
                "the local forward's ssh command adds a proxy, tunnel or "
                "configuration beyond its frozen profile"
            )
        try:
            resolved = await asyncio.to_thread(
                resolve_effective_config, args,
                env=ssh_process_env(config),
                timeout=EXACT_FORWARDS_RESOLVE_TIMEOUT,
            )
        except (SSHProfileResolutionError, OSError, ValueError, subprocess.SubprocessError):
            # Raised below, outside this handler: ssh -G's stderr can name the
            # destination and must not ride along as context.
            resolved = None
        if resolved is None:
            detail = "could not resolve the local forward's ssh configuration"
        elif not _routes_directly(resolved):
            detail = (
                "the ssh configuration routes through a proxy or tunnel, which an "
                "exact local forward does not support"
            )
        elif not forwards_only_one_local(resolved):
            detail = "the ssh configuration adds forwarding beyond the requested local forward"
        elif not _stays_in_foreground(resolved):
            detail = (
                "the local forward's ssh configuration would share or background "
                "its connection or open another channel"
            )
        else:
            return
        self._raise_refusal(detail)

    @redacted_exit("local forward prepare")
    async def prepare(self) -> SSHConfig:
        """Freeze and vet this exact forward's profile without starting ``ssh``.

        Runs the same freeze and ``ssh -G`` check as an attempt, on a command
        line whose ports stand in for ones not known yet; raises the same
        value-free refusals. Returns the frozen config, which a later
        exact forward to the real port reuses as it is.
        """
        if not self._exact_forwards:
            raise ValueError("only an exact local forward is prepared")
        config = await self._frozen_config()
        args = build_forward_ssh_args(
            config, self._fixed_local_port or 1, self._remote_port,
            remote_host=self._remote_host, extra_options=self._extra_options,
        )
        await self._require_exact_forwards(args, config)
        return config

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
