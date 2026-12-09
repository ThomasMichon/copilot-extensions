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
import fcntl
import functools
import json
import os
import signal
import stat
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, TypeVar, cast

from agent_procutil.daemon_instances import daemon_entrypoint

from ..session_preferences import execution_receipt
from . import host_registration as reg
from .child_io import finish_stderr_capture
from .host import SessionHost
from .host_auth import HostAuth
from .host_custody import install_owner_stop, process_start_ticks, reap_child
from .host_shutdown import SHUTDOWN_DEADLINE_S, drain, set_child_subreaper
from .launch_v2 import EXIT_FAILED, LAUNCH_ENV, LaunchRequest
from .launcher import _ACQUISITION_ENV, _require_receiving_policy, _spawn_child
from .startup_admission import CONTEXT_ENV as _STARTUP_ENV, StartupAdmissionClient

if sys.platform == "win32":  # pragma: no cover - the v2 far side is POSIX-only
    raise ImportError("the v2 Session Host requires a POSIX far side")

_CallableT = TypeVar("_CallableT", bound=Callable[..., Any])


class _DaemonDecorator(Protocol):
    def __call__(self, function: _CallableT, /) -> _CallableT: ...

if TYPE_CHECKING:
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


def run_child(dirfd: int, request: LaunchRequest, secret: str, write_fd: int) -> int:
    """Run the Host in the forked child; return its exit status."""
    reply = _Reply(write_fd)
    try:
        _detach()
        os.environ[LAUNCH_ENV] = request.launch_id
        _admit(request)
        held = _acquire(dirfd, request.launch_id, request.recorded)
        asyncio.run(run_v2_host(dirfd, request, secret, held, reply))
        return 0
    except reg.RegistrationError as error:
        reply.error(error.code)
    except BaseException:
        # A failure after the claim leaves it: the launch is spent.
        reply.error("host-failed")
    return EXIT_FAILED


@daemon_entrypoint("agent-bridge-session-host", source=__file__, purpose="production")
async def run_v2_host(
    dirfd: int, request: LaunchRequest, secret: str,
    held: Held, reply: _Reply,
) -> None:
    """Start copilot, serve, register, reply; run until shutdown finishes."""
    cwd, policy_context = request.cwd, request.policy_context
    child_argv = request.child_argv
    startup_context = os.environ.get(_STARTUP_ENV)
    startup = StartupAdmissionClient(startup_context) if startup_context is not None else None
    effective_env = dict(os.environ)

    def admit_execution() -> None:
        _require_receiving_policy(cwd, policy_context)
        if startup is not None:
            startup.check(child_argv, cwd, request.session_id, effective_env)

    try:
        from ..preference_attestation import SHELL_MARKER

        spawn = functools.partial(
            _spawn_child, policy_context=policy_context, before_exec=admit_execution,
        )
        if child_argv[0] == SHELL_MARKER:
            from .preference_spawn import spawn_attested

            child, receipt = await spawn_attested(
                child_argv, cwd, None, spawn, before_exec=admit_execution,
            )
        else:
            child = await spawn(child_argv, cwd, None)
            receipt = execution_receipt(child_argv, None, child.pid or 0)
    finally:
        if startup is not None:
            startup.close()
    launch_id = request.launch_id
    host = SessionHost(
        child, preference_receipt=receipt, lifetime_policy="acp",
        v2_auth=HostAuth(bytes.fromhex(secret), request.session_id, launch_id),
        drain_complete=lambda: reg.remove_launch_files(dirfd, launch_id),
    )
    tasks: list[asyncio.Task[Any]] = []
    finished = False
    uninstall_stop = install_owner_stop(host, child)
    try:
        port = await host.serve(port=0)
        reg.write_registration(
            dirfd, session_id=request.session_id, launch_id=launch_id, port=port,
            host_pid=held.host_pid, host_start_ticks=held.host_start_ticks,
            host_sid=held.host_sid, boot_id=cast(str, request.recorded["boot_id"]),
        )
        reply.send({
            "port": port, "host_pid": held.host_pid,
            "host_start_ticks": held.host_start_ticks, "host_sid": held.host_sid,
        })
        tasks.append(asyncio.create_task(host.serve_forever()))
        tasks.append(asyncio.create_task(host.wait_child()))
        done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            await task
        finished = True
    except BaseException as error:
        # Answer now; the teardown below can take up to its own deadline.
        reply.error(error.code if isinstance(error, reg.RegistrationError) else "host-failed")
        raise
    finally:
        uninstall_stop()
        for task in tasks:
            task.cancel()
        try:
            await host.close()
        finally:
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                try:
                    await reap_child(child)
                finally:
                    try:
                        if not finished:
                            await drain_failed_start(child)
                    finally:
                        await finish_stderr_capture(child)


async def drain_failed_start(child: Any) -> int:
    """Kill and reap what copilot left behind when shutdown never ran.

    A failed start (the bind or the registration write failing after copilot
    started) or a failure while serving closes the Host without its shutdown
    routine, and killing copilot alone would leave the descendants this
    subreaper inherited running. This drain is bounded by the shutdown
    deadline. It never calls the drain-complete callback: the claim stays,
    because the launch is spent (design A.13, rows 13-1 and 13-9). Returns
    the number of processes still outstanding.
    """
    loop = asyncio.get_running_loop()
    waiter = asyncio.ensure_future(child.wait())
    try:
        return await drain(waiter, child.pid, loop.time() + SHUTDOWN_DEADLINE_S, clock=loop.time)
    finally:
        if not waiter.done():
            waiter.cancel()
        elif not waiter.cancelled():
            waiter.exception()
