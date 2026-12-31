"""Supervised credential-relay reverse-forward channel.

``SupervisedRelayForward`` owns a dedicated ``ssh -N -R`` process for a
host-local credential relay, plus a small monitor loop that re-establishes the
forward when the process dies or an optional serving probe says the far side is
not usable. The channel uses the same :class:`SSHConfig` as the
ConnectionManager, including a CodeSpace's ``gh cs ssh`` ``ProxyCommand`` via
``-F`` config files, but it does **not** share the coordination/ACP SSH
connection's lifetime.

The agent-bridge detached Session-Host path uses this seam to keep credential
relay lifetime independent from frontend reattach. An optional
``host_port_resolver`` lets the host-side target of the ``-R`` follow a relay
that rebinds a new port across a daemon restart, while the CodeSpace-listen
port stays stable (dotfiles #855).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from .config_sources import SSHConfig
from .forward import build_forward_ssh_args
from .locks import process_identity
from .process import run_process_cleanup, terminate_ssh_process_tree
from .proxy import (
    create_ssh_subprocess, low_integrity_kwargs, redaction_kwargs, ssh_process_env,
)
from .redaction import (
    RedactedSSHConnectionError, redacted_body, redacted_call, redacted_exit, retrieve_outcome,
)
from .relay_preflight import (
    GATE_REPLACED, RelayPreflightDenied as RelayPreflightDenied, bounded_backoff,
    cancel_and_settle_tasks, cancel_tasks, cap_backoff_for_deadline, compute_monitor_delay,
    evaluate_preflight_gate, retain_probe_task, run_bounded_serving_probe,
    run_interruptible_reconnect_gate, sleep_interruptible, validate_positive_interval,
)

log = logging.getLogger("ssh-manager.relay")

_ESTABLISH_ATTEMPTS = 4
# Inherited by the ssh root and every ProxyCommand descendant it starts, so
# teardown can prove which processes this supervisor owns (Linux).
_OWNER_ENV = "SSH_MANAGER_RELAY_OWNER"
_READY_SETTLE_MAX = 0.25
_FORWARD_DIAGNOSTIC_TAIL = 128
_REMOTE_FORWARD_FAILURE_MARKERS = (
    "remote port forwarding failed",
    "warning: remote port forwarding failed for listen port",
)


class _VenueStopped(ConnectionError):
    """A reconnect gate definitively reported the remote venue as stopped."""


@dataclass(frozen=True)
class _SettleResult:
    ready: bool
    stderr: str
    remote_forward_failed: bool = False
    raw_tail: str = field(default="", compare=False, repr=False)


class SupervisedRelayForward:
    """Dedicated, self-healing ``ssh -N -R`` channel for a credential relay.

    ``start()`` establishes one reverse-forward process and launches a monitor
    task. The host-side supervisor's reliable native signals are process death
    and establish-time remote-forward-failure stderr. When supplied,
    ``serving_probe`` is an injection point for a future end-to-end,
    CodeSpace-side serving check; a false result is treated as unhealthy and
    causes the process to be killed and re-established with bounded exponential
    backoff.

    The remote bind is loopback-to-loopback:
    ``<relay_port>:127.0.0.1:<host_port>`` -- symmetric by default, but when a
    ``host_port_resolver`` is supplied the host-side target is re-resolved live
    on each (re-)establish so it follows a relay that rebinds after a daemon
    restart, while the CodeSpace-listen ``relay_port`` stays stable (#855).
    ``ExitOnForwardFailure=yes`` is set: the channel carries only this ``-R``,
    so a failed remote bind leaves nothing worth keeping. Without it OpenSSH
    stays connected with no forward -- silently, since a CodeSpace's
    ``LogLevel=quiet`` hides the warning and the bind reply often arrives after
    the readiness window -- and the far side has no relay until something
    kills the process. With it, ssh exits and the monitor re-establishes the
    forward with backoff, including once a stale far-side listener (a previous
    connection the CodeSpace hasn't reaped yet) lets go of the port.
    ``establish()`` still watches stderr during the readiness window and
    retries a bind failure it sees there.

    ``reconnect_gate`` (optional) is consulted before every monitor-driven
    re-establish. Reconnecting through a ProxyCommand such as ``gh codespace
    ssh`` can start a stopped venue, so a gate that returns ``False`` (the
    venue is stopped) retires the supervisor instead of reconnecting; a gate
    that raises is inconclusive and the attempt is skipped (no connect) and
    retried after backoff. The initial ``start()`` is never gated.

    ``preflight_gate`` (optional) is consulted before **both** initial
    ``start()`` / ``establish()`` and monitor-driven reconnects. It returns
    either ``None`` (no expiry) or a finite ``time.monotonic()`` deadline after
    which the active forward is proactively torn down and re-preflighted. A
    gate that raises :class:`RelayPreflightDenied` (or returns an already-
    expired deadline) prevents ``ssh`` from spawning and backs off in the
    monitor at ``retry_after`` / ``preflight_retry_interval`` without
    busy-looping.

    ``redact_diagnostics`` (default off) keeps every log record, every error
    leaving ``establish``/``start``/``stop`` and every background task's
    outcome value-free: no ssh argv, destination, stderr or exception text,
    only the stage, attempt counts, local ports and exception type names
    (see :mod:`ssh_manager.redaction`). Use it
    when the far side or its ssh configuration is not trusted to stay out of
    logs; the default keeps full diagnostics.
    """

    def __init__(
        self,
        config: SSHConfig,
        relay_port: int,
        *,
        monitor_interval: float = 15.0,
        backoff_base: float = 1.0,
        backoff_max: float = 30.0,
        ready_timeout: float = 40.0,
        serving_probe: Callable[[], Awaitable[bool]] | None = None,
        host_port_resolver: Callable[[], int] | None = None,
        on_pid_change: Callable[[], None] | None = None,
        reconnect_gate: Callable[[], Awaitable[bool]] | None = None,
        preflight_gate: Callable[[], Awaitable[float | None]] | None = None,
        preflight_retry_interval: float = 60.0,
        redact_diagnostics: bool = False,
        low_integrity: bool = False,
        remote_bind_host: str | None = None,
        host_port: int | None = None,
    ) -> None:
        if type(low_integrity) is not bool:
            raise ValueError("low_integrity must be a boolean")
        if remote_bind_host is not None and remote_bind_host not in (
            "127.0.0.1", "::1", "localhost",
        ):
            raise ValueError("reverse bind requires an exact loopback host")
        if host_port is not None:
            if type(host_port) is not int or not 1 <= host_port <= 65535:
                raise ValueError("reverse target requires a positive TCP port")
            if host_port_resolver is not None:
                raise ValueError("select either a fixed reverse target or a resolver")
        validated_preflight_retry = validate_positive_interval(
            preflight_retry_interval, "preflight_retry_interval",
        )
        self._config = config
        self._redact = bool(redact_diagnostics)
        self._low_integrity = low_integrity
        self._relay_port = int(relay_port)
        if (remote_bind_host is not None or host_port is not None) and (
            type(relay_port) is not int or not 1 <= relay_port <= 65535
        ):
            raise ValueError("explicit reverse bind requires a positive TCP port")
        self._remote_bind_host = remote_bind_host
        self._host_port = host_port
        self._host_port_resolver = host_port_resolver
        self._established_host_port: int | None = None
        self._monitor_interval = float(monitor_interval)
        self._backoff_base = float(backoff_base)
        self._backoff_max = float(backoff_max)
        self._ready_timeout = float(ready_timeout)
        self._serving_probe = serving_probe
        self._on_pid_change = on_pid_change
        self._reconnect_gate = reconnect_gate
        self._preflight_gate = preflight_gate
        self._preflight_retry_interval = validated_preflight_retry
        self._auth_deadline: float | None = None
        self._preflight_blocked = False
        self._last_preflight_error: str | None = None
        self._last_preflight_retry_after: float | None = None
        self._initial_preflight_delay: float | None = None
        self._teardown_failures = 0
        self._generation = 0
        self._established_generation = 0
        self._stop_epoch = 0
        self._stop_event: asyncio.Event | None = None
        self._pending_restart_target: tuple[int, asyncio.subprocess.Process | None] | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._lifecycle_owner: asyncio.Task[Any] | None = None
        self._monitor_wake: asyncio.Event | None = None
        self._probe_tasks: set[asyncio.Task[Any]] = set()
        self._proc: asyncio.subprocess.Process | None = None
        self._monitor_task: asyncio.Task[None] | None = None
        self._stopped = False
        self._retired = False
        self._gated_establish = False
        self._owner_token = uuid.uuid4().hex
        self._cleanup_tasks: set[asyncio.Task[None]] = set()

    @property
    def is_alive(self) -> bool:
        """Whether the supervised ``ssh -N -R`` process is currently running."""
        return self._proc is not None and self._proc.returncode is None

    @property
    def retired(self) -> bool:
        """Whether the monitor gave up because the reconnect gate said stop."""
        return self._retired

    @property
    def auth_deadline(self) -> float | None:
        """Monotonic expiry deadline for the active preflighted forward, if any."""
        return self._auth_deadline

    @property
    def preflight_blocked(self) -> bool:
        """Whether the relay is currently backing off after a preflight denial."""
        return self._preflight_blocked

    @property
    def last_preflight_error(self) -> str | None:
        """Last preflight denial message (value-free when redacting), if any."""
        return self._last_preflight_error

    @property
    def process_pid(self) -> int | None:
        """The current ``ssh -N -R`` child pid, when one is live."""
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return None
        pid = getattr(proc, "pid", None)
        return pid if isinstance(pid, int) and pid > 0 else None

    @property
    def process_birth_identity(self) -> str | None:
        pid = self.process_pid
        return process_identity(pid) if isinstance(pid, int) and pid > 0 else None

    def _target(self) -> str:
        return "<redacted>" if self._redact else self._config.ssh_target

    def _detail(self, value: object) -> str:
        """``value`` as text, or only an exception's type name when redacting."""
        if not self._redact:
            return str(value)
        return type(value).__name__ if isinstance(value, BaseException) else "<redacted>"

    def _connection_error(self, message: str) -> ConnectionError:
        """``message`` (value-free when redacting) as this relay's establish error."""
        if not self._redact:
            return ConnectionError(message)
        return RedactedSSHConnectionError(
            "credential relay establish", "ConnectionError", detail=message,
        )

    def _notify_pid_change(self) -> None:
        callback = self._on_pid_change
        if callback is None:
            return
        try:
            callback()
        except Exception as exc:  # noqa: BLE001 - best-effort state refresh
            log.warning("Credential relay pid-change callback failed: %s", self._detail(exc))

    def _resolve_host_port(self) -> int:
        """Resolve the host-side ``-R`` target port.

        Defaults to the (stable) CodeSpace-listen ``relay_port`` so behavior is
        unchanged without a resolver. When a ``host_port_resolver`` is supplied,
        its positive result wins -- so the host target follows a relay that
        rebinds a new port after a daemon restart while the listen port (which
        the agent's ``LC_GIT_CREDENTIAL_RELAY`` is frozen to) stays put (#855).
        """
        if self._host_port is not None:
            return self._host_port
        if self._host_port_resolver is not None:
            try:
                resolved = int(self._host_port_resolver() or 0)
            except Exception:  # noqa: BLE001 - resolver is best-effort
                resolved = 0
            if resolved > 0:
                return resolved
        return self._relay_port

    def _now(self) -> float:
        return time.monotonic()

    def _preflight_delay(self, exc: RelayPreflightDenied) -> float:
        if exc.retry_after is not None:
            return exc.retry_after
        return (
            self._last_preflight_retry_after
            if self._last_preflight_retry_after is not None
            else self._preflight_retry_interval
        )

    def _record_preflight_retry(self, retry_after: float | None) -> None:
        self._last_preflight_retry_after = retry_after

    async def _run_preflight(self) -> float | None:
        self._stop_event = self._stop_event or asyncio.Event()
        if not self._stopped:
            self._stop_event.clear()
        self._last_preflight_retry_after = None
        try:
            resolved = await evaluate_preflight_gate(
                self._preflight_gate, self._now, redact=self._redact,
                stop_event=self._stop_event, retain=self._retain_probe_task,
                on_retry_after=self._record_preflight_retry,
            )
        except asyncio.CancelledError:
            raise
        except RelayPreflightDenied as exc:
            self._auth_deadline, self._preflight_blocked = None, True
            if exc.retry_after is not None:
                self._last_preflight_retry_after = exc.retry_after
            self._last_preflight_error = "preflight denied" if self._redact else str(exc)
            raise
        except ValueError:
            self._auth_deadline = self._last_preflight_retry_after = None
            raise
        self._last_preflight_retry_after = None
        return resolved

    @contextlib.asynccontextmanager
    async def _lifecycle_section(self) -> AsyncIterator[None]:
        current = asyncio.current_task()
        if current is not None and self._lifecycle_owner is current:
            yield
            return
        async with self._lifecycle_lock:
            self._lifecycle_owner = current
            try:
                yield
            finally:
                self._lifecycle_owner = None

    @redacted_exit("credential relay establish", passthrough=(_VenueStopped, RelayPreflightDenied))
    async def establish(self) -> None:
        """Spawn the reverse-forward process and wait for it to stay alive.

        There is no local ``-L`` socket to probe for a reverse-only forward.
        Readiness is therefore "the process stayed alive during a short settle
        window and did not report a remote-forward bind failure on stderr". If
        the remote bind fails while ssh stays alive, the process is killed and
        retried after a short bounded backoff so a stale far-side listener has
        time to release. If ssh exits immediately, stderr is captured and
        surfaced as a :class:`ConnectionError`.
        """
        stop_epoch = self._stop_epoch
        async with self._lifecycle_section():
            if self._stop_epoch != stop_epoch:
                return
            if self.is_alive:
                if self._auth_deadline is None or self._now() < self._auth_deadline:
                    return
                await self._cancel_process()
            if self._proc is not None:
                self._proc = None

            host_port = self._resolve_host_port()
            spec = f"{self._relay_port}:127.0.0.1:{host_port}"
            if self._remote_bind_host is not None:
                host = "[::1]" if self._remote_bind_host == "::1" else self._remote_bind_host
                spec = f"{host}:{spec}"
            last_err = ""
            for attempt in range(1, _ESTABLISH_ATTEMPTS + 1):
                # A monitor-driven reconnect re-checks the gate before every spawn:
                # the venue may have been stopped during the backoff below.
                if self._gated_establish and attempt > 1:
                    allowed = await self._reconnect_allowed()
                    if allowed is not True:
                        message = (
                            "credential relay reconnect to "
                            f"{self._target()} declined by its reconnect gate"
                        )
                        if allowed is False:
                            raise _VenueStopped(message)
                        raise self._connection_error(message)
                deadline = await self._run_preflight()
                if self._stopped or self._stop_epoch != stop_epoch:
                    self._auth_deadline = None
                    return
                args = build_forward_ssh_args(
                    self._config,
                    None,
                    None,
                    reverse_forwards=[spec],
                    exit_on_forward_failure=True,
                )
                log.debug(
                    "Establishing credential relay reverse-forward (attempt %d/%d): %s",
                    attempt, _ESTABLISH_ATTEMPTS,
                    "<redacted>" if self._redact else " ".join(args),
                )
                proc = await create_ssh_subprocess(
                    *args,
                    config=self._config,
                    env=ssh_process_env(self._config, {_OWNER_ENV: self._owner_token}),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                    **redaction_kwargs(self._redact),
                    **low_integrity_kwargs(self._low_integrity),
                )
                self._proc = proc
                self._generation += 1
                self._auth_deadline = deadline
                self._notify_pid_change()
                if self._stopped or self._stop_epoch != stop_epoch:
                    await self._cancel_process()
                    return
                try:
                    settled = await self._wait_settled(proc)
                except asyncio.CancelledError:
                    await self._terminate(proc)
                    self._clear_proc(proc)
                    raise
                if self._stopped or self._stop_epoch != stop_epoch:
                    if self._proc is proc:
                        await self._cancel_process()
                    else:
                        await self._terminate(proc)
                    return
                if settled.ready:
                    if deadline is not None and self._now() >= deadline:
                        if self._proc is proc:
                            await self._cancel_process()
                        self._preflight_blocked = True
                        message = (
                            "credential relay preflight denied"
                            if self._redact
                            else "preflight authorization expired during establish"
                        )
                        self._last_preflight_error = (
                            "preflight denied" if self._redact else message
                        )
                        raise RelayPreflightDenied(message)
                    self._established_generation = self._generation
                    self._auth_deadline = deadline
                    self._preflight_blocked = False
                    self._last_preflight_error = None
                    self._initial_preflight_delay = None
                    self._established_host_port = host_port
                    self._notify_pid_change()
                    self._wake_monitor()
                    log.info(
                        "Credential relay reverse-forward up on %s (-R %s)",
                        self._target(),
                        spec,
                    )
                    return

                stderr = settled.stderr or await self._drain_stderr(proc)
                last_err = stderr or last_err or "ssh exited"
                if self._redact:
                    # Only which way it failed, never what ssh or the far side said.
                    stderr = last_err = (
                        "remote port forwarding failed" if settled.remote_forward_failed
                        else "ssh exited" if proc.returncode is not None
                        else "not ready"
                    )
                exited_early = proc.returncode is not None
                await self._terminate(proc)
                self._clear_proc(proc)

                # This channel runs with ExitOnForwardFailure, so an early exit is
                # almost always the remote bind failing -- and under a CodeSpace's
                # LogLevel=quiet ssh may exit without saying so. Retry either way.
                if (settled.remote_forward_failed or exited_early) \
                        and attempt < _ESTABLISH_ATTEMPTS:
                    delay = min(
                        self._backoff_max,
                        max(2.0, self._backoff_base * (2 ** (attempt - 1))),
                    )
                    log.warning(
                        "Credential relay remote -R bind failed on %s "
                        "(attempt %d/%d); retrying in %.1fs: %s",
                        self._target(),
                        attempt,
                        _ESTABLISH_ATTEMPTS,
                        delay,
                        stderr.strip() or "remote port forwarding failed",
                    )
                    woken = await self._sleep_interruptible(delay)
                    if woken and self.is_alive:
                        return
                    continue
                break

            if not self.is_alive:
                self._auth_deadline = None
            raise self._connection_error(
                "credential relay reverse-forward to "
                f"{self._target()} did not come up: {last_err}"
            )

    @redacted_exit("credential relay start")
    async def start(self) -> None:
        """Establish the relay channel and start the self-healing monitor."""
        start_epoch = self._stop_epoch
        async with self._lifecycle_section():
            if self._stop_epoch != start_epoch:
                return
            self._stopped = False
            self._retired = False
            was_alive = self.is_alive
            prior_proc = self._proc
            if self.is_alive:
                if self._auth_deadline is not None and self._now() >= self._auth_deadline:
                    await self._cancel_process()
            if not self.is_alive:
                self._auth_deadline = None
                self._preflight_blocked = False
                self._last_preflight_error = None
                self._last_preflight_retry_after = None
                self._initial_preflight_delay = None
                self._teardown_failures = 0
            try:
                await self.establish()
            except RelayPreflightDenied as exc:
                if self._stopped or self._stop_epoch != start_epoch:
                    return
                delay = self._preflight_delay(exc)
                self._initial_preflight_delay = delay
                log.warning(
                    "Credential relay preflight denied on %s; retrying in %.1fs: %s",
                    self._target(), delay, self._detail(exc),
                )
            else:
                self._initial_preflight_delay = None
            if self._stopped or self._stop_epoch != start_epoch:
                return
            if self._monitor_task is None or self._monitor_task.done():
                self._monitor_wake = asyncio.Event()
                self._monitor_task = asyncio.create_task(
                    redacted_body(self._redact, "credential relay monitor", self._monitor),
                    name="ssh-manager-relay-monitor",
                )
                if self._redact:
                    self._monitor_task.add_done_callback(
                        retrieve_outcome("credential relay monitor", log),
                    )
            elif not was_alive or self._proc is not prior_proc:
                self._wake_monitor()

    @redacted_exit("credential relay stop")
    async def stop(self) -> None:
        """Stop monitoring and tear down the relay process (idempotent)."""
        self._stopped = True
        self._stop_epoch += 1
        if self._stop_event is not None:
            self._stop_event.set()
        self._initial_preflight_delay = None
        self._preflight_blocked = False
        self._wake_monitor()
        task = self._monitor_task
        self._monitor_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await redacted_call(self._redact, "credential relay monitor", task)
            except asyncio.CancelledError:
                pass
        try:
            await self._cancel_process()
        finally:
            await cancel_and_settle_tasks(self._probe_tasks)

    def stop_nowait(self) -> None:
        """Synchronously stop monitoring and kill the relay's process tree."""
        self._stopped = True
        self._stop_epoch += 1
        if self._stop_event is not None:
            self._stop_event.set()
        self._initial_preflight_delay = None
        self._preflight_blocked = False
        self._auth_deadline = None
        self._teardown_failures = 0
        self._wake_monitor()
        cancel_tasks(self._probe_tasks)
        task = self._monitor_task
        self._monitor_task = None
        if task is not None and not task.done():
            task.cancel()
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        self._kill_tree_nowait(proc)
        self._notify_pid_change()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        cleanup = loop.create_task(
            redacted_body(
                self._redact, "credential relay cleanup", lambda: self._terminate(proc),
            ),
        )
        self._cleanup_tasks.add(cleanup)
        cleanup.add_done_callback(self._cleanup_tasks.discard)
        if self._redact:
            cleanup.add_done_callback(retrieve_outcome("credential relay cleanup", log))

    def _kill_owned_descendants(self) -> int:
        """SIGKILL surviving processes this supervisor spawned (Linux only).

        A ProxyCommand child (e.g. ``gh codespace ssh``) can outlive its ssh
        root, after which the root's process group id is no longer provably
        ours. Ownership is proven instead by the per-supervisor token in each
        process's inherited environment, re-checked after pinning the process
        with a pidfd so a reused PID is never signalled. Returns the count.

        Other platforms cannot prove ownership of an orphan this way and skip
        the sweep: Windows releases its registered ProxyCommand owner instead
        (``_terminate``), and elsewhere a stdio ProxyCommand exits on EOF once
        its ssh root's pipes close.
        """
        if not (
            sys.platform.startswith("linux")
            and hasattr(os, "pidfd_open")
            and hasattr(signal, "pidfd_send_signal")
        ):
            return 0
        marker = f"{_OWNER_ENV}={self._owner_token}".encode()

        def owned(pid: int) -> bool:
            try:
                with open(f"/proc/{pid}/environ", "rb") as fh:
                    return marker in fh.read().split(b"\0")
            except OSError:
                return False

        killed = 0
        try:
            pids = [int(e.name) for e in os.scandir("/proc") if e.name.isdigit()]
        except OSError:
            return 0
        for pid in pids:
            if pid == os.getpid() or not owned(pid):
                continue
            try:
                fd = os.pidfd_open(pid)
            except OSError:
                continue
            try:
                if owned(pid):  # still the same process: the pidfd pins its PID
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                    killed += 1
            except OSError:
                pass
            finally:
                os.close(fd)
        return killed

    def _kill_tree_nowait(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is None:
            try:
                proc.kill()
            except (ProcessLookupError, OSError):
                pass
        try:
            self._kill_owned_descendants()
        except Exception as exc:  # noqa: BLE001 - best-effort sync teardown
            log.warning("Credential relay descendant sweep failed: %s", self._detail(exc))

    async def _terminate(self, proc: asyncio.subprocess.Process) -> None:
        """Kill ``proc`` and any owned descendants that outlived the root."""
        await self._kill(proc)
        try:
            self._kill_owned_descendants()
        except Exception as exc:  # noqa: BLE001 - never skip the owner release
            log.warning("Credential relay descendant sweep failed: %s", self._detail(exc))
        # Releases a Windows ProxyCommand owner even when the root had already
        # exited (``terminate_ssh_process_tree`` only runs for a live root).
        await run_process_cleanup(proc)

    def _wake_monitor(self) -> None:
        if self._monitor_wake is not None:
            self._monitor_wake.set()

    def _retain_probe_task(self, task: asyncio.Task[Any]) -> None:
        retain_probe_task(self._probe_tasks, task, redact=self._redact, log=log)

    async def _sleep_interruptible(self, delay: float) -> bool:
        if self._monitor_wake is None:
            self._monitor_wake = asyncio.Event()
        return await sleep_interruptible(self._sleep, self._monitor_wake, delay)

    def _next_monitor_delay(self) -> float:
        if self._initial_preflight_delay is not None:
            delay, self._initial_preflight_delay = self._initial_preflight_delay, None
            return delay
        return compute_monitor_delay(
            is_alive=self.is_alive, auth_deadline=self._auth_deadline, now=self._now,
            monitor_interval=self._monitor_interval, backoff_base=self._backoff_base,
            backoff_max=self._backoff_max, teardown_failures=self._teardown_failures,
        )

    async def _monitor(self) -> None:
        try:
            while not self._stopped:
                try:
                    woken = await self._sleep_interruptible(self._next_monitor_delay())
                    if self._stopped:
                        return
                    if woken:
                        continue
                    observed_generation = self._generation
                    observed_proc = self._proc
                    reason = await self._restart_reason()
                    if reason is not None:
                        self._pending_restart_target = (observed_generation, observed_proc)
                        try:
                            if not await self._restart_with_backoff(reason):
                                return
                        finally:
                            self._pending_restart_target = None
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if (
                        self.is_alive
                        and self._auth_deadline is not None
                        and self._now() >= self._auth_deadline
                    ):
                        self._teardown_failures += 1
                    log.warning(
                        "Credential relay monitor iteration failed: %s", self._detail(exc),
                    )
        except asyncio.CancelledError:
            raise

    def _retire(self, reason: str) -> bool:
        """End supervision because the venue is stopped; returns ``False``."""
        self._preflight_blocked = False
        if not self.is_alive:
            self._auth_deadline = None
        if not self._stopped:
            self._retired = True
            log.info(
                "Credential relay to %s retired (%s): the remote venue "
                "is stopped, so reconnecting would restart it",
                self._target(),
                reason,
            )
        return False

    async def _reconnect_allowed(self) -> bool | None:
        """Consult the reconnect gate: True=go, False=retire, None=unknown."""
        if self._stopped:
            return False
        gate = self._reconnect_gate
        if gate is None:
            return True
        try:
            return bool(await gate())
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning(
                "Credential relay reconnect gate for %s was inconclusive; "
                "not reconnecting this attempt",
                self._target(),
            )
            return None

    async def _run_serving_probe(self) -> str | None:
        probe = self._serving_probe
        if probe is None:
            return None
        self._monitor_wake = self._monitor_wake or asyncio.Event()
        captured_generation, captured_proc = self._generation, self._proc

        def _still_current() -> bool:
            return self._generation == captured_generation and self._proc is captured_proc

        async def _expire_captured() -> None:
            async with self._lifecycle_section():
                if _still_current():
                    await self._cancel_process()

        return await run_bounded_serving_probe(
            probe, deadline=self._auth_deadline, now=self._now, sleep=self._sleep,
            wake=self._monitor_wake, still_current=_still_current, on_expired=_expire_captured,
            retain=self._retain_probe_task, redact=self._redact, detail=self._detail, log=log,
        )

    async def _restart_reason(self) -> str | None:
        if not self.is_alive:
            return "preflight retry" if self._preflight_blocked else "process exited"
        if self._auth_deadline is not None and self._now() >= self._auth_deadline:
            return "preflight authorization expired"
        if self._established_host_port is not None:
            current = self._resolve_host_port()
            if current != self._established_host_port:
                return (
                    "host relay port changed "
                    f"({self._established_host_port} -> {current})"
                )
        return await self._run_serving_probe()

    def _replaced(self, since_generation: int) -> bool:
        return (
            self.is_alive and self._generation != since_generation
            and self._established_generation == self._generation
        )

    async def _restart_with_backoff(self, reason: str) -> bool:
        """Re-establish the relay; return ``False`` when the monitor should end."""
        target = self._pending_restart_target
        self._pending_restart_target = None
        expected_generation = target[0] if target is not None else None
        expected_proc = target[1] if target is not None else None
        failures = 0
        while not self._stopped:
            async with self._lifecycle_section():
                if expected_generation is not None and self._generation != expected_generation:
                    if self._replaced(expected_generation):
                        return True
                    expected_proc = self._proc
                if expected_proc is None or self._proc is expected_proc:
                    await self._cancel_process()
                checked_generation = self._generation
                expected_generation = checked_generation
                expected_proc = self._proc
            self._monitor_wake = self._monitor_wake or asyncio.Event()
            allowed = await run_interruptible_reconnect_gate(
                self._reconnect_allowed, wake=self._monitor_wake,
                still_current=lambda: not self._replaced(checked_generation),
                retain=self._retain_probe_task,
            )
            if allowed is GATE_REPLACED:
                return True
            if allowed is False:
                async with self._lifecycle_section():
                    if self._replaced(checked_generation):
                        return True
                    return self._retire(reason)
            if allowed is None:
                failures += 1
                delay = bounded_backoff(self._backoff_base, self._backoff_max, failures)
                if await self._sleep_interruptible(delay) and self._replaced(checked_generation):
                    return True
                continue
            try:
                log.warning(
                    "Credential relay reverse-forward unhealthy (%s); re-establishing",
                    reason,
                )
                self._gated_establish = self._reconnect_gate is not None
                try:
                    await self.establish()
                finally:
                    self._gated_establish = False
                return True
            except asyncio.CancelledError:
                raise
            except _VenueStopped:
                async with self._lifecycle_section():
                    if self._replaced(checked_generation):
                        return True
                    if expected_proc is None or self._proc is expected_proc:
                        await self._cancel_process()
                    return self._retire(reason)
            except RelayPreflightDenied as exc:
                failures = 0
                delay = self._preflight_delay(exc)
                log.warning(
                    "Credential relay preflight denied on %s; retrying in %.1fs: %s",
                    self._target(), delay, self._detail(exc),
                )
                if await self._sleep_interruptible(delay) and self._replaced(checked_generation):
                    return True
                continue
            except Exception as exc:
                if not self._retry_establish_failure(exc):
                    log.warning("Credential relay reconnect held: %s", self._detail(exc))
                    return False
                failures += 1
                delay = cap_backoff_for_deadline(
                    self._backoff_base, self._backoff_max, failures,
                    is_alive=self.is_alive, auth_deadline=self._auth_deadline, now=self._now,
                )
                log.warning(
                    "Credential relay reverse-forward re-establish failed "
                    "(attempt %d): %s; retrying in %.1fs",
                    failures, self._detail(exc), delay,
                )
                if await self._sleep_interruptible(delay) and self._replaced(checked_generation):
                    return True
        return False

    def _retry_establish_failure(self, exc: Exception) -> bool:
        """Fixed-port relays retain their existing reconnect behavior."""
        return True

    async def _wait_settled(
        self, proc: asyncio.subprocess.Process,
    ) -> _SettleResult:
        stderr_parts: list[str] = []
        settle = min(self._ready_timeout, _READY_SETTLE_MAX)
        deadline = asyncio.get_running_loop().time() + max(0.0, settle)
        while True:
            stderr = await self._read_stderr_available(proc)
            if stderr:
                stderr_parts.append(stderr)
                combined = "".join(stderr_parts)
                if self._remote_forward_failed(combined):
                    return _SettleResult(
                        False, combined.strip(), True, combined[-_FORWARD_DIAGNOSTIC_TAIL:],
                    )
            combined = "".join(stderr_parts)
            if proc.returncode is not None:
                return _SettleResult(
                    False, combined.strip(), False, combined[-_FORWARD_DIAGNOSTIC_TAIL:],
                )
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return _SettleResult(
                    True, combined.strip(), False, combined[-_FORWARD_DIAGNOSTIC_TAIL:],
                )
            await asyncio.sleep(min(0.05, remaining))

    @staticmethod
    def _remote_forward_failed(stderr: str) -> bool:
        lower = stderr.lower()
        return any(marker in lower for marker in _REMOTE_FORWARD_FAILURE_MARKERS)

    @staticmethod
    async def _read_stderr_available(
        proc: asyncio.subprocess.Process,
        *,
        timeout: float = 0.01,
    ) -> str:
        if proc.stderr is None:
            return ""
        try:
            raw = await asyncio.wait_for(proc.stderr.read(4096), timeout=timeout)
        # On Python <=3.10 ``asyncio.wait_for`` raises ``asyncio.TimeoutError``
        # (a ``concurrent.futures.TimeoutError``), which is NOT the builtin
        # ``TimeoutError`` -- so it must be caught explicitly or a routine
        # "no stderr yet" poll escapes and fails relay establish (dotfiles
        # #1549). ``forward.py`` already does this; keep the two in lockstep.
        except (asyncio.TimeoutError, TimeoutError, OSError):
            return ""
        return raw.decode(errors="replace")

    def _clear_proc(self, proc: asyncio.subprocess.Process) -> None:
        if self._proc is proc:
            self._proc = None
            self._generation += 1
            self._auth_deadline = None
            self._teardown_failures = 0

    async def _cancel_process(self) -> None:
        async with self._lifecycle_section():
            proc = self._proc
            if proc is not None:
                await self._terminate(proc)
                self._clear_proc(proc)
                self._notify_pid_change()
            else:
                self._auth_deadline = None
                self._teardown_failures = 0

    @staticmethod
    async def _drain_stderr(proc: asyncio.subprocess.Process) -> str:
        if proc.stderr is None:
            return ""
        try:
            raw = await asyncio.wait_for(proc.stderr.read(4096), timeout=2.0)
        except (asyncio.TimeoutError, TimeoutError, OSError):
            return ""
        return raw.decode(errors="replace").strip()

    @staticmethod
    async def _kill(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is None:
            await terminate_ssh_process_tree(proc)
        try:
            await asyncio.wait_for(proc.communicate(), timeout=5.0)
        except (asyncio.TimeoutError, TimeoutError, ProcessLookupError):
            pass

    async def _sleep(self, delay: float) -> None:
        await asyncio.sleep(delay)
