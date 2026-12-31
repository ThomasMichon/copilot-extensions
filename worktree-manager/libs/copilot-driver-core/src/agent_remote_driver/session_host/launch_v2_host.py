"""The forked half of ``--launch-v2``: become the detached v2 Session Host.

:func:`run_child` runs in the child that :mod:`.launch_v2` forks. It leaves
the launching session, takes the session lock and the launch claim, starts
copilot, serves the authenticated listener and publishes the registration
hint. It then writes one JSON line on the reply pipe -- the facts the
foreground prints as the ready line, or ``{"error": <code>}`` -- and keeps
serving until its shutdown routine finishes (design sections 6.1 and 7.1).
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import functools
import json
import logging
import os
import signal
import stat
import sys
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, TypeVar, cast

from agent_procutil.daemon_instances import daemon_entrypoint

from ..session_preferences import execution_receipt
from . import host_registration as reg
from .child_io import finish_stderr_capture
from .host import SessionHost
from .host_auth import HostAuth
from .host_custody import install_owner_stop, process_start_ticks, reap_child
from .host_shutdown import SHUTDOWN_DEADLINE_S, X_WRITE_BOUND_S, drain, set_child_subreaper
from .launch_v2 import EXIT_FAILED, LAUNCH_ENV, LaunchRequest
from .launcher import _ACQUISITION_ENV, _require_receiving_policy, _spawn_child
from .startup_admission import CONTEXT_ENV as _STARTUP_ENV, StartupAdmissionClient

if sys.platform == "win32":  # pragma: no cover - the v2 far side is POSIX-only
    raise ImportError("the v2 Session Host requires a POSIX far side")

_CallableT = TypeVar("_CallableT", bound=Callable[..., Any])
_ResultT = TypeVar("_ResultT")
log = logging.getLogger("agent-bridge.session-host")


class _DaemonDecorator(Protocol):
    def __call__(self, function: _CallableT, /) -> _CallableT: ...

if TYPE_CHECKING:
    from .far_frontend import FrontendPlacement, PlacedFrontend

    daemon_entrypoint = cast(Callable[..., _DaemonDecorator], daemon_entrypoint)

_LOCK_OPEN = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC


class Held(NamedTuple):
    """The session lock this Host keeps open, and the facts its claim records."""

    lock: int
    host_pid: int
    host_start_ticks: int
    host_sid: int


class _Reply:
    """The one line this Host owes the foreground on the reply pipe."""

    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd

    def send(self, value: dict[str, object]) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        # The foreground may already have given up; the Host carries on.
        try:
            data = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
            while data:
                data = data[os.write(fd, data):]
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def error(self, code: str) -> None:
        self.send({"error": code})


def _detach() -> None:
    """Leave the launching session and its stdio; outlive the exec channel."""
    os.setsid()
    null = os.open(os.devnull, os.O_RDWR)
    try:
        for fd in (0, 1, 2):
            os.dup2(null, fd)
    finally:
        if null > 2:
            os.close(null)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)


def _acquire(
    dirfd: int, launch_id: str, recorded: dict[str, object],
    *, subreaper: Callable[[], bool] = set_child_subreaper,
) -> Held:
    """Become a subreaper, take the session lock, then create the claim.

    The returned lock descriptor must stay open while this Host runs. Without
    a subreaper a drain could not hold the descendants copilot leaves behind
    (copilot's tree is never killed by a descendant census), so that refusal
    comes before the lock and the claim.
    """
    if not subreaper():
        raise reg.RegistrationError("no-subreaper")
    lock = os.open(reg.HOST_LOCK, _LOCK_OPEN, 0o600, dir_fd=dirfd)
    try:
        if not stat.S_ISREG(os.fstat(lock).st_mode):
            raise reg.RegistrationError("unsafe-directory")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise reg.RegistrationError("busy") from None
        pid = os.getpid()
        ticks = process_start_ticks(pid)
        if not ticks.isdigit():
            raise reg.RegistrationError("host-failed")
        held = Held(lock, pid, int(ticks), os.getsid(0))
        claim = {
            "kind": "host", "host_pid": held.host_pid,
            "host_start_ticks": held.host_start_ticks, "host_sid": held.host_sid,
            "boot_id": recorded["boot_id"], "pidns": recorded["pidns"],
            "init_start": recorded["init_start"],
        }
        if not reg.create_claim(dirfd, launch_id, claim):
            raise reg.RegistrationError("fenced")
    except BaseException:
        os.close(lock)
        raise
    return held


def _admit(request: LaunchRequest) -> None:
    """Refuse a launch the receiving policy denies, before it takes the claim."""
    try:
        _require_receiving_policy(request.cwd, request.policy_context)
        if os.environ.get(_ACQUISITION_ENV) is not None:
            raise ValueError("Original launch context requires its receiving owner")
    except Exception:
        raise reg.RegistrationError("policy-refused") from None


def run_child(
    dirfd: int, request: LaunchRequest, secret: str, write_fd: int, *,
    frontend: FrontendPlacement | None = None,
) -> int:
    """Run the Host in the forked child; return its exit status."""
    reply = _Reply(write_fd)
    try:
        _detach()
        os.environ[LAUNCH_ENV] = request.launch_id
        _admit(request)
        held = _acquire(dirfd, request.launch_id, request.recorded)
        asyncio.run(run_v2_host(dirfd, request, secret, held, reply, frontend=frontend))
        return 0
    except reg.RegistrationError as error:
        reply.error(error.code)
    except BaseException:
        # A failure after the claim leaves it: the launch is spent.
        reply.error("host-failed")
    return EXIT_FAILED


class HostFailed(reg.RegistrationError):
    """The Host failed after its claim; the launch is spent."""

    def __init__(self) -> None:
        super().__init__("host-failed")


class _Publication:
    """Orders the registration's publication before its removal (design 7.1).

    Publication and the drain-complete step both run synchronously on the
    event loop, so this object alone decides their order. The registration
    is written only while the Host's shutdown routine has not started, and
    the drain-complete step removes the launch's files only once it has been
    written. If the routine starts first, nothing is published, the claim
    stays and the launch ends in the failure teardown. So a registration is
    never written after the claim is gone, and the claim is never removed
    while this launch's registration is still to be written.
    """

    def __init__(self, dirfd: int, launch_id: str) -> None:
        self._dirfd = dirfd
        self._launch_id = launch_id
        self._published = False

    def publish(self, host: SessionHost, **facts: Any) -> None:
        shutdown = host.v2_shutdown
        if shutdown is None or shutdown.deadline is not None:
            # A Host already shutting down never becomes ready.
            raise HostFailed()
        reg.write_registration(self._dirfd, launch_id=self._launch_id, **facts)
        self._published = True

    def release(self) -> None:
        """The drain-complete step: remove the registration, then the claim."""
        if not self._published:
            # The routine then reports ``incomplete``: the launch is spent.
            raise RuntimeError("the registration was never published; the claim stays")
        reg.remove_launch_files(self._dirfd, self._launch_id)


class _Started:
    """What this launch has started so far, for its failure teardown.

    ``held`` keeps every process the launch spawned by its process object,
    from the moment the spawn returns until teardown has waited for it, so
    nothing that fails afterwards (an attestation, a reap that times out)
    can leave it to the drain as a bare PID. ``unheld`` records a spawn that
    raised after its process may have started, whose object was lost.
    """

    def __init__(self) -> None:
        self.child: Any = None
        self.host: SessionHost | None = None
        self.frontend: PlacedFrontend | None = None
        self.held: list[Any] = []
        self.unheld = False

    def holding(self, spawn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        """Wrap ``spawn`` so its process is held before anything else runs."""

        async def spawn_held(*args: Any, **kwargs: Any) -> Any:
            try:
                process = await spawn(*args, **kwargs)
            except BaseException:
                self.unheld = True
                raise
            # No await between the spawn's return and this append.
            self.held.append(process)
            return process

        return spawn_held


class _TermGuard:
    """SIGTERM handling outside the Host's own owner stop.

    Until the Host has sent its ready reply and installed its owner stop
    (while copilot is spawned and attested, and while the Host binds and
    publishes its registration) a SIGTERM cancels the launch, which routes
    it through the failure teardown. Once teardown begins later SIGTERMs are
    ignored: the default action would end the Host mid-drain and leave the
    descendants it inherited running.

    asyncio picks a signal's handler when it reads the signal, and runs it
    on a later loop iteration. A SIGTERM read just before the owner stop is
    installed can therefore reach this guard after the Host became ready;
    :meth:`hand_off` sends it on to the owner stop instead.
    """

    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.current_task()
        self._tearing_down = False
        self._handed_off = False
        self._forwarded = False
        self._installed = False

    def install(self) -> bool:
        try:
            self._loop.add_signal_handler(signal.SIGTERM, self._on_sigterm)
        except (NotImplementedError, RuntimeError, ValueError):
            return False
        self._installed = True
        return True

    def _on_sigterm(self) -> None:
        if self._tearing_down:
            return
        if self._handed_off:
            # The owner stop now holds SIGTERM: deliver it there, once, so a
            # handler that was never replaced cannot loop.
            if not self._forwarded:
                self._forwarded = True
                os.kill(os.getpid(), signal.SIGTERM)
            return
        task, self._task = self._task, None
        if task is not None:
            task.cancel()

    def hand_off(self) -> None:
        """The Host is ready: its owner stop handles SIGTERM from now on."""
        self._handed_off = True

    def teardown(self) -> bool:
        """Ignore SIGTERM from now on; True when this guard holds the handler.

        Replacing the owner stop's handler, instead of removing it, leaves no
        moment in which SIGTERM has its default action.
        """
        self._tearing_down = True
        return self.install()

    def remove(self) -> None:
        if self._installed:
            with contextlib.suppress(Exception):
                self._loop.remove_signal_handler(signal.SIGTERM)


@daemon_entrypoint("agent-bridge-session-host", source=__file__, purpose="production")
async def run_v2_host(
    dirfd: int, request: LaunchRequest, secret: str,
    held: Held, reply: _Reply, *, frontend: FrontendPlacement | None = None,
) -> None:
    """Start copilot, serve, register, reply; run until shutdown finishes.

    Every failure after the claim -- spawn, attestation, construction, bind,
    registration, serving or the shutdown routine itself -- ends in
    :func:`fail_teardown` (design 7.1, A.13).
    """
    started = _Started()
    guard = _TermGuard()
    guard.install()
    try:
        await _serve(dirfd, request, secret, held, reply, started, guard, frontend=frontend)
    except BaseException as error:
        guard.teardown()
        code = error.code if isinstance(error, reg.RegistrationError) else "host-failed"
        await fail_teardown(reply, code, started)
        raise
    finally:
        guard.remove()
        if started.frontend is not None:
            started.frontend.close()


async def _serve(
    dirfd: int, request: LaunchRequest, secret: str, held: Held,
    reply: _Reply, started: _Started, guard: _TermGuard, *, frontend: FrontendPlacement | None = None,
) -> None:
    cwd, policy_context = request.cwd, request.policy_context
    child_argv = request.child_argv
    startup_context = os.environ.get(_STARTUP_ENV)
    if frontend is not None and startup_context is not None:
        raise reg.RegistrationError("frontend-mode-refused")
    startup = StartupAdmissionClient(startup_context) if startup_context is not None else None
    effective_env = dict(os.environ)

    def admit_execution() -> None:
        _require_receiving_policy(cwd, policy_context)
        if startup is not None:
            startup.check(child_argv, cwd, request.session_id, effective_env)

    try:
        from ..preference_attestation import SHELL_MARKER

        if frontend is not None:
            from .far_frontend import place_frontend

            admit_execution()
            started.frontend = await place_frontend(
                dirfd, request, held, frontend, started.holding(asyncio.create_subprocess_exec),
            )
        spawn = started.holding(functools.partial(
            _spawn_child, policy_context=policy_context, before_exec=admit_execution,
        ))
        if child_argv[0] == SHELL_MARKER:
            from .preference_spawn import spawn_attested

            # A refused or failed attestation reaps its own wrapper; the
            # failure teardown waits for it through its held process object
            # and drains whatever it started.
            started.child, receipt = await spawn_attested(
                child_argv, cwd, None, spawn, before_exec=admit_execution,
            )
        else:
            started.child = await spawn(child_argv, cwd, None)
            receipt = execution_receipt(child_argv, None, started.child.pid or 0)
    finally:
        if startup is not None:
            startup.close()
    child, launch_id = started.child, request.launch_id
    publication = _Publication(dirfd, launch_id)
    held_frontend_children = (
        tuple(process for process in started.held if process is not child) if frontend is not None else ()
    )
    host = started.host = SessionHost(
        child, preference_receipt=receipt, lifetime_policy="acp",
        v2_auth=HostAuth(bytes.fromhex(secret), request.session_id, launch_id),
        drain_complete=publication.release,
    )
    if held_frontend_children:
        shutdown = host.v2_shutdown
        if shutdown is None:
            raise HostFailed()
        shutdown.own_additional_children(held_frontend_children)
    uninstall_stop: Callable[[], None] | None = None
    try:
        port = await host.serve(port=0)
        if started.frontend is not None:
            from zdd.private_protocol import Deadline

            started.frontend.receipt(Deadline(1))
        publication.publish(
            host, session_id=request.session_id, port=port,
            host_pid=held.host_pid, host_start_ticks=held.host_start_ticks,
            host_sid=held.host_sid, boot_id=cast(str, request.recorded["boot_id"]),
        )
        reply.send({
            "port": port, "host_pid": held.host_pid,
            "host_start_ticks": held.host_start_ticks, "host_sid": held.host_sid,
        })
        # Only a ready Host has an owner stop. Until here a SIGTERM cancels
        # the launch into the failure teardown. The publication, the reply
        # and this install run without yielding, so a SIGTERM read during
        # them, or read earlier but handled only now, reaches the owner stop.
        guard.hand_off()
        uninstall_stop = install_owner_stop(host, child)
        # Until the shutdown routine (normal or failed) has finished.
        await host.wait_child()
        shutdown = host.v2_shutdown
        if shutdown is None or shutdown.failed:
            raise HostFailed()
    finally:
        if not guard.teardown() and uninstall_stop is not None:
            uninstall_stop()
    await host.close()
    await reap_child(child)
    for process in held_frontend_children:
        await reap_child(process)
    await finish_stderr_capture(child)


async def fail_teardown(reply: _Reply, code: str, started: _Started) -> int:
    """The one teardown for every failure after the claim (design 7.1).

    Answers the foreground if it is still waiting, closes the Host, reaps
    every held process through its process object and kills and reaps every
    descendant this subreaper inherited, within the shutdown deadline. A held
    process whose reap timed out stays held: the drain keeps its PID out of
    the listing and waits for its process object until the deadline. It
    never calls the drain-complete callback: the claim stays, because the
    launch is spent (design A.13). Each step runs even when an earlier one
    fails. Returns the number of processes still outstanding.
    """
    reply.error(code)
    loop = asyncio.get_running_loop()
    now = loop.time()
    host, held = started.host, list(started.held)
    shutdown = host.v2_shutdown if host is not None else None
    began = shutdown.deadline if shutdown is not None else None
    # A routine that already ran keeps its deadline; the drain still gets
    # a short pass for whatever that routine could not finish.
    deadline = max(now + SHUTDOWN_DEADLINE_S if began is None else began, now + X_WRITE_BOUND_S)
    if host is not None:
        await _logged(host.close(), "close")
    for process in held:
        await _logged(reap_child(process), "reap")
    remaining = await _logged(_drain_after(held, deadline, started.unheld), "drain")
    for process in held:
        await _logged(finish_stderr_capture(process), "stderr")
    return 1 if remaining is None else remaining


async def _drain_after(held: list[Any], deadline: float, require_pin: bool) -> int:
    loop = asyncio.get_running_loop()
    waits = [(asyncio.ensure_future(process.wait()), process.pid) for process in held]
    try:
        return await drain(waits, deadline, clock=loop.time, require_pin=require_pin)
    finally:
        for waiter, _pid in waits:
            if not waiter.done():
                waiter.cancel()
            elif not waiter.cancelled():
                waiter.exception()


async def _logged(step: Awaitable[_ResultT], name: str) -> _ResultT | None:
    try:
        return await step
    except Exception:
        log.warning("Session Host failure teardown step %s failed", name, exc_info=True)
        return None
