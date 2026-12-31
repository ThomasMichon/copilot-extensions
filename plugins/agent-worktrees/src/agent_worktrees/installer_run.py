"""Run a runtime installer under a deadline that owns its whole process tree.

``subprocess.run(timeout=...)`` kills only the immediate child: the installer's
own ``pwsh``/``bash`` descendants (``uv``, a staged installer copy, a build)
keep running and can publish a slot after the updater has already labelled
the run from its timer. :func:`run_installer` instead

* starts the installer inside a kill-on-close Job on Windows (daemons it
  starts break away through ``agent_procutil.spawn_daemon``) or in its own
  session on POSIX, and on deadline expiry kills that whole tree (on POSIX,
  every process still in the session, whatever its process group);
* judges the outcome by the runtime's receipt -- the ``deploy-manifest.json``
  version the installer publishes -- rather than by the exit code alone, so
  an installer that exits 0 without activating the target is a failure, and
  a deadline that expires after the slot was published says so.

Statuses keep the shapes :func:`update_events.classify_status` already maps:
``OK``, ``installer exited <rc>`` (75/76/124 keep their outcomes),
``timed out (...)`` and a plain failure line for a missing receipt.
"""

from __future__ import annotations

import dataclasses
import codecs
import io
import math
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Any, BinaryIO, TYPE_CHECKING, TypedDict, cast

from agent_procutil import JobHandle, contained_test_mode, no_window_kwargs, spawn_sync_in_kill_on_close_job
from agent_procutil._output_relay import OutputRelayExitError
from agent_procutil.streaming import SyncProcessOutput

from . import push_timeout
from .installer_diagnostics import Launch

if TYPE_CHECKING:
    from agent_procutil.owned_process import UnreapedChild

#: How long to wait for a killed tree's root to be reaped before reporting.
_REAP_GRACE_S = 30.0
#: Exit code of the installers' own self-stage watchdog kill.
_WATCHDOG_EXIT = 124


@dataclasses.dataclass(frozen=True)
class InstallerRun:
    status: str
    rc: int | None
    receipt_version: str | None
    receipt_complete: bool
    duration_s: float
    diagnostics: dict[str, Any] | None = None


class InstallerCleanupError(RuntimeError):
    """Post-launch failure; retain native custody when cleanup is unverified."""

    def __init__(
        self, message: str, *, process: UnreapedChild | None = None,
        job: JobHandle | None = None,
    ) -> None:
        super().__init__(message)
        self.process = process
        self.job = job


class InstallerLaunchError(RuntimeError):
    """The strict launcher refused the child before execution."""


class InstallerActivityError(RuntimeError):
    """Native activity observation failed after verified process-tree settlement."""


class InstallerRelayError(OSError):
    """Receiptless relay failure, with the installer's exit before cleanup."""

    def __init__(self, relay: OutputRelayExitError, native_exit: int | None) -> None:
        observed = "unknown" if native_exit is None else str(native_exit)
        super().__init__(
            f"installer output transport failed: {relay}; "
            f"installer exit {observed}; publication unverified"
        )
        self.native_exit = native_exit


class _DiagnosticCapture(TypedDict, total=False):
    diagnostic_prefix: bool


def _spawn(
    argv: Sequence[str], cwd: Path | None, env: Mapping[str, str], capture: bool,
    output_fd: int | None = None, *, require_tree_exit: bool = False,
) -> tuple[subprocess.Popen[Any], JobHandle | None]:
    # Keep channels distinct while observing their raw bytes for progress.
    stdio: dict[str, Any] = {
        "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True,
        "encoding": "utf-8", "errors": "replace",
    } if capture else {}
    if output_fd is not None:
        stdio = {"stdout": output_fd, "stderr": output_fd}
    if os.name == "nt":
        # Without a Job the deadline could not own the tree, so refuse to run.
        strict: dict[str, Any] = (
            {"allow_breakaway": False, **no_window_kwargs()}
            if require_tree_exit else {}
        )
        return cast(
            "tuple[subprocess.Popen[Any], Any | None]",
            spawn_sync_in_kill_on_close_job(
                list(argv), cwd=cwd, env=dict(env), require_job=True, **strict, **stdio),
        )
    # Contained test mode keeps the child in the harness's own group.
    session: dict[str, Any] = {} if contained_test_mode() else {"start_new_session": True}
    return subprocess.Popen(list(argv), cwd=cwd, env=dict(env), **session, **stdio), None


def _all_pids() -> list[int]:
    if os.path.isdir("/proc"):
        return [int(name) for name in os.listdir("/proc") if name.isdigit()]
    listing = subprocess.run(["ps", "-A", "-o", "pid="], capture_output=True,
                             text=True, timeout=10, check=False).stdout
    return [int(tok) for tok in listing.split() if tok.isdigit()]


def _start_time(pid: int) -> str | None:
    """When ``pid`` started: tells a reused PID apart from the process it was."""
    if os.path.isdir("/proc"):
        try:
            with open(f"/proc/{pid}/stat", "rb") as stat:
                # The command name (field 2) may contain spaces and parentheses.
                tail = stat.read().rsplit(b")", 1)[1].split()
        except (OSError, IndexError):
            return None
        return None if not tail or tail[0] == b"Z" else tail[19].decode()
    try:
        started = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                                 text=True, timeout=10, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return started or None


def _session_census(sid: int) -> dict[int, str]:
    """``{pid: start time}`` of every live process in session ``sid``."""
    census = {}
    getsid: Callable[[int], int] = getattr(os, "getsid")
    for pid in _all_pids():
        try:
            if pid == os.getpid() or getsid(pid) != sid:
                continue
        except OSError:
            continue
        started = _start_time(pid)
        if started is not None:
            census[pid] = started
    return census


@dataclasses.dataclass(frozen=True)
class _Member:
    pid: int
    started: str
    pidfd: int | None


def _bind(pid: int, started: str) -> _Member | None:
    """Pin a census entry to its process (a pidfd on Linux), or None if it is gone."""
    pidfd = None
    if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
        try:
            pidfd = os.pidfd_open(pid)
        except ProcessLookupError:
            return None
        except OSError:
            pidfd = None
    # The census saw this start time; anything else at this PID is another process.
    if _start_time(pid) != started:
        if pidfd is not None:
            os.close(pidfd)
        return None
    return _Member(pid, started, pidfd)


def _send(member: _Member, sig: int) -> None:
    try:
        if member.pidfd is not None:
            getattr(signal, "pidfd_send_signal")(member.pidfd, sig)
        elif _start_time(member.pid) == member.started:
            os.kill(member.pid, sig)
    except OSError:
        pass


def _still_member(member: _Member, sid: int) -> bool:
    try:
        getsid: Callable[[int], int] = getattr(os, "getsid")
        return getsid(member.pid) == sid and _start_time(member.pid) == member.started
    except OSError:
        return False


def _kill_session(proc: subprocess.Popen[Any]) -> None:
    """Kill every process in the installer's session.

    The installers' self-stage watchdog runs the staged copy under ``set -m``,
    which gives it its own process group, so a group kill misses it; it stays
    in the installer's session. Daemons started with ``setsid`` have left the
    session and survive. Each member is pinned to the process the census saw
    (a reused PID is never signalled) and stopped; a stopped process cannot
    leave the session, so it is killed only if it is still a member once
    stopped, and resumed otherwise.
    """
    sid = proc.pid
    for _ in range(3):  # members forked mid-sweep are caught by the next pass
        members = [m for m in (_bind(pid, started)
                               for pid, started in _session_census(sid).items()) if m]
        if not members:
            break
        try:
            for member in members:
                _send(member, getattr(signal, "SIGSTOP"))
            for member in members:
                _send(
                    member, getattr(signal, "SIGKILL") if _still_member(member, sid)
                    else getattr(signal, "SIGCONT"),
                )
        finally:
            for member in members:
                if member.pidfd is not None:
                    os.close(member.pidfd)
    try:
        proc.kill()
    except OSError:
        pass


def _sweep_exited_session(proc: subprocess.Popen[Any]) -> None:
    """After the installers' own watchdog kill (exit 124), clear what is left.

    The watchdog signals only the staged installer's group, so a descendant
    that ignored the signal or changed groups can still publish. The installer
    is reaped, but its id stays reserved while any session member lives; a
    process holding that id now means the session is gone and the id reused.
    """
    if _start_time(proc.pid) is None:
        _kill_session(proc)


def _kill_tree(
    proc: subprocess.Popen[Any], job: JobHandle | None, capture: SyncProcessOutput | None = None,
) -> str:
    """Kill the whole tree; return whatever captured output remains."""
    if job is not None:
        job.close()
    elif os.name != "nt" and not contained_test_mode():
        if proc.returncode is None or _start_time(proc.pid) is None:
            _kill_session(proc)
    else:
        push_timeout._kill_tree(proc)
    try:
        out, _ = (
            capture.finish(_REAP_GRACE_S, stop_at_idle=os.name != "nt") if capture is not None
            else proc.communicate(timeout=_REAP_GRACE_S)
        )
    except subprocess.TimeoutExpired:
        if capture is not None:
            raise InstallerCleanupError("installer output did not settle after process-tree retirement") from None
        out = None
    return cast(str, out or "")


def _settle_strict_tree(
    proc: subprocess.Popen[Any], job: JobHandle | None, capture: SyncProcessOutput | None,
) -> None:
    if job is None:
        raise RuntimeError("owned Windows Job is unavailable")
    deadline = time.monotonic() + _REAP_GRACE_S
    job.terminate_and_wait(_REAP_GRACE_S)
    if capture is not None:
        capture.finish(max(0, deadline - time.monotonic()), stop_at_idle=True)
    else:
        proc.communicate(timeout=max(0, deadline - time.monotonic()))


def _judge(
    rc: int | None, expired: bool, target: str | None, deployed: str | None,
) -> tuple[str, bool]:
    from .reconcile import _versions_equal

    complete = bool(target and deployed and _versions_equal(deployed, target))
    # 124 is the installer's own watchdog kill: the same deadline, one level down.
    if expired or rc == _WATCHDOG_EXIT:
        where = "slot published; deadline hit during cutover" if complete else (
            "deadline hit during build")
        return f"timed out ({where})", complete
    if rc != 0:
        return f"installer exited {rc}", complete
    if target is None or complete:
        return "OK", complete
    return (
        f"runtime not at target after a successful installer exit "
        f"(deployed {deployed or 'nothing'}, expected {target})"
    ), complete


def run_installer(
    argv: Sequence[str],
    *,
    cwd: Path | None,
    env: Mapping[str, str],
    deadline_s: float,
    target_version: str | None = None,
    receipt: Callable[[], str | None] | None = None,
    log: Callable[[str], None] | None = None,
    output_fd: int | None = None,
    require_tree_exit: bool = False,
    on_settled: Callable[[], None] | None = None,
    native_write_deadline: float | None = None,
    diagnostics: bool = False,
    diagnostic_plugin: str = "agent-worktrees",
) -> InstallerRun:
    """Run a deadline-owned installer with optional exact diagnostic discovery.

    ``diagnostics`` reserves an unattributed launch request before spawning;
    only native writer evidence establishes installer entry. The additive
    result never changes status, exit, receipt judgment, stdio or containment.
    See :func:`_run_with_resources` for those existing execution contracts.
    """
    arguments: dict[str, Any] = dict(
        cwd=cwd, env=env, deadline_s=deadline_s, target_version=target_version,
        receipt=receipt, log=log, output_fd=output_fd, require_tree_exit=require_tree_exit,
        on_settled=on_settled, native_write_deadline=native_write_deadline,
    )
    if not diagnostics:
        return _run_with_resources(argv, **arguments)
    launch = Launch(env, plugin=diagnostic_plugin)
    if diagnostic_plugin == "agent-worktrees":
        arguments["env"] = launch.environment
    if launch.helper is not None:
        arguments["launch"] = launch
    started = time.monotonic()
    try:
        result = _run_with_resources(argv, **arguments)
    except InstallerRelayError as error:
        return InstallerRun(
            str(error), error.native_exit, None, False, time.monotonic() - started,
            diagnostics=launch.finish(),
        )
    except BaseException:
        launch.finish()
        raise
    outcome = "timeout" if result.status.startswith("timed out") else (
        "spawn-failed" if result.rc is None else "returned"
    )
    return dataclasses.replace(result, diagnostics=launch.finish(
        outcome, native_exit=result.rc,
        receipt_matched=target_version is not None and result.receipt_complete,
    ))


def _run_with_resources(
    argv: Sequence[str],
    *,
    cwd: Path | None,
    env: Mapping[str, str],
    deadline_s: float,
    target_version: str | None = None,
    receipt: Callable[[], str | None] | None = None,
    log: Callable[[str], None] | None = None,
    output_fd: int | None = None,
    require_tree_exit: bool = False,
    on_settled: Callable[[], None] | None = None,
    native_write_deadline: float | None = None,
    launch: Launch | None = None,
) -> InstallerRun:
    """Keep native output live; deliver legacy logs after verified producer settlement.

    Strict POSIX execution uses the existing unreaped-group owner. Its optional
    settlement callback runs only after native scope and output-worker cleanup;
    Windows retains its existing strict Job executor and external witness.
    ``native_write_deadline`` opts a strict Windows caller into held-Job write
    activity, with this absolute monotonic cap and unchanged inactivity allowance.
    """
    if log is not None and output_fd is not None:
        raise ValueError("installer output_fd and log are mutually exclusive")
    if on_settled is not None and (not require_tree_exit or os.name == "nt"):
        raise ValueError("installer settlement callback requires the strict POSIX group owner")
    if native_write_deadline is not None and (
        os.name != "nt" or not require_tree_exit
        or isinstance(native_write_deadline, bool) or not math.isfinite(native_write_deadline)
    ):
        raise ValueError("native write activity requires a strict Windows Job and finite deadline")
    with ExitStack() as resources:
        try:
            spools = {
                name: cast(BinaryIO, resources.enter_context(tempfile.TemporaryFile()))
                for name in ("stdout", "stderr")
            } if log is not None else None
        except Exception as error:
            if require_tree_exit:
                raise InstallerLaunchError(f"installer output preparation failed: {error}") from error
            raise
        if require_tree_exit and os.name != "nt":
            return _run_posix_owned(
                argv, cwd=cwd, env=env, deadline_s=deadline_s,
                target_version=target_version, receipt=receipt, log=log,
                output_fd=output_fd, spools=spools, on_settled=on_settled,
            )
        return _run_installer(
            argv, cwd=cwd, env=env, deadline_s=deadline_s,
            target_version=target_version, receipt=receipt, log=log,
            output_fd=output_fd, require_tree_exit=require_tree_exit,
            output_spools=spools,
            native_write_deadline=native_write_deadline,
            launch=launch,
        )


_CUSTODY_LOCK = threading.Lock()


def _participant_environment() -> dict[str, str]:
    """Serialize shared ``BorrowedCustody`` IPC round trips across parallel workers."""
    from update_driver import participant_environment

    with _CUSTODY_LOCK:
        return dict(participant_environment())


def _run_posix_owned(
    argv: Sequence[str], *, cwd: Path | None, env: Mapping[str, str], deadline_s: float,
    target_version: str | None, receipt: Callable[[], str | None] | None,
    log: Callable[[str], None] | None, output_fd: int | None,
    spools: Mapping[str, BinaryIO] | None, on_settled: Callable[[], None] | None,
) -> InstallerRun:
    from agent_procutil import SyncProcessLaunchError
    from agent_procutil.owned_process import OwnedCleanupError, _PreparationTimeout, run_owned

    started = time.monotonic()
    try:
        env = {**env, **_participant_environment()}
        fds = (
            {name: spool.fileno() for name, spool in spools.items()} if spools is not None
            else {name: output_fd for name in ("stdout", "stderr")} if output_fd is not None
            else {name: getattr(sys, name).fileno() for name in ("stdout", "stderr")}
        )
    except Exception as error:
        raise InstallerLaunchError(f"installer context preparation failed: {error}") from error
    expired, rc = False, None
    try:
        result = run_owned(
            list(argv), timeout=None, inactivity_timeout=deadline_s,
            cwd=cwd, env=dict(env), output_fds=fds, capture=False,
            on_settled=on_settled or (lambda: None),
        )
        rc = result.returncode
    except _PreparationTimeout as error:
        raise InstallerLaunchError("installer budget expired before launch") from error
    except subprocess.TimeoutExpired:
        expired = True
    except OwnedCleanupError as error:
        raise InstallerCleanupError(
            "owned POSIX group or output cleanup unverified",
            process=error.process, job=error.job,
        ) from error
    except SyncProcessLaunchError as error:
        raise InstallerLaunchError(str(error)) from error
    for spool in (spools or {}).values():
        assert log is not None
        spool.seek(0)
        reader = io.TextIOWrapper(spool, encoding="utf-8", errors="replace", newline="\n")
        try:
            for line in reader:
                log(line.rstrip("\r\n"))
        finally:
            reader.detach()
    deployed = receipt() if receipt is not None else None
    status, complete = _judge(rc, expired, target_version, deployed)
    return InstallerRun(status, rc, deployed, complete, time.monotonic() - started)


def _run_installer(
    argv: Sequence[str], *, cwd: Path | None, env: Mapping[str, str],
    deadline_s: float, target_version: str | None,
    receipt: Callable[[], str | None] | None, log: Callable[[str], None] | None,
    output_fd: int | None, require_tree_exit: bool,
    output_spools: Mapping[str, BinaryIO] | None,
    native_write_deadline: float | None = None,
    launch: Launch | None = None,
) -> InstallerRun:
    """Run ``argv`` until it exits or emits nothing for ``deadline_s``; never raises for a
    spawn failure (it becomes the status).

    ``receipt`` returns the runtime's published version (``None`` when there is
    none); with ``target_version`` it decides success. Without a target the
    exit code alone decides, as before. With ``log``, stdout and stderr are
    passed to it as complete lines after process-tree settlement (with a final
    partial line); native output remains live through a cancellable relay.
    ``output_fd`` streams both
    channels to an owning human-output adapter without bypassing containment
    or receipt judgment. It cannot be combined with ``log``.

    ``require_tree_exit`` is Windows-only: prohibit breakaway and confirm an
    empty Job before returning any launched command's outcome. Cleanup failure
    raises ``InstallerCleanupError``, never a retry-licensing timeout outcome.
    Spawn OS errors propagate in this mode so the caller retains native codes.
    A containment refusal raises ``InstallerLaunchError`` before execution.
    """
    started = time.monotonic()
    if log is not None and output_fd is not None:
        raise ValueError("installer output_fd and log are mutually exclusive")
    if require_tree_exit and os.name != "nt":
        raise ValueError("confirmed process-tree exit requires a Windows Job")
    helper = globals().get("_participant_environment")
    if callable(helper):
        participant_env = helper()
    else:
        from update_driver import participant_environment

        participant_env = dict(participant_environment())
    env = {**env, **participant_env}
    decoders = {name: codecs.getincrementaldecoder("utf-8")(errors="replace")
                for name in ("stdout", "stderr")}
    pending = {"stdout": "", "stderr": ""}
    inherited = {"stdout": sys.stdout, "stderr": sys.stderr}
    descriptors = {}
    if log is None and output_fd is None:
        for name, stream in inherited.items():
            try:
                descriptors[name] = stream.fileno()
            except (AttributeError, io.UnsupportedOperation):
                descriptors[name] = None
    if output_fd is not None:
        descriptors = {name: output_fd for name in ("stdout", "stderr")}
    elif output_spools is not None:
        descriptors = {name: spool.fileno() for name, spool in output_spools.items()}

    def relay(name: str, chunk: bytes) -> None:
        if log is not None or descriptors.get(name) is None:
            text = decoders[name].decode(chunk)
            if log is None:
                inherited[name].write(text)
                inherited[name].flush()
            else:
                pending[name] += text
                while "\n" in pending[name]:
                    line, pending[name] = pending[name].split("\n", 1)
                    log(line.rstrip("\r"))

    def deliver_output() -> None:
        assert capture is not None
        capture.deliver()
        for name, spool in (output_spools or {}).items():
            spool.seek(0)
            while chunk := spool.read(4096):
                relay(name, chunk)

    def relay_failure(error: BaseException, native_exit: int | None) -> InstallerRelayError | None:
        if not isinstance(error, OutputRelayExitError):
            return None
        if launch is not None and launch.relay_exit is None:
            launch.relay_exit = error.returncode
            launch.observed_native_exit = native_exit
        return InstallerRelayError(error, native_exit)

    cancel_event = None
    cancel_error: type[BaseException] = KeyboardInterrupt
    try:
        from ._update_parallel import _ParallelUpdateCancelled, current_cancel_event

        cancel_event = current_cancel_event()
        cancel_error = _ParallelUpdateCancelled
    except ImportError:
        cancel_event = None
    if cancel_event is not None and cancel_event.is_set():
        raise cancel_error("parallel runtime update cancelled")
    if native_write_deadline is not None and time.monotonic() >= native_write_deadline:
        raise InstallerLaunchError("payload absolute budget expired before launch")
    try:
        strict = {"require_tree_exit": True} if require_tree_exit else {}
        proc, job = _spawn(argv, cwd, env, True, **strict)
    except (OSError, RuntimeError) as exc:
        if require_tree_exit:
            if isinstance(exc, OSError):
                raise
            raise InstallerLaunchError(str(exc)) from exc
        return InstallerRun(str(exc)[:120], None, None, False, time.monotonic() - started)
    capture = None
    expired = False
    try:
        diagnostic_capture: _DiagnosticCapture = (
            {"diagnostic_prefix": True} if launch is not None else {}
        )
        capture = SyncProcessOutput(
            proc, on_output=relay if output_spools is None and any(
                fd is None for fd in descriptors.values()
            ) else None,
            output_fds={name: fd for name, fd in descriptors.items() if fd is not None},
            capture=False,
            **diagnostic_capture,
        )
        activity: dict[str, Any] = {}
        if native_write_deadline is not None:
            from agent_procutil.job_activity import JobWriteActivity

            activity = {
                "activity_observer": JobWriteActivity(cast(JobHandle, job)),
                "deadline": native_write_deadline,
            }
        if cancel_event is not None:
            active_cancel = cancel_event

            def _check_cancelled() -> None:
                if active_cancel.is_set():
                    raise cancel_error("parallel runtime update cancelled")

            activity["on_wait"] = _check_cancelled
        try:
            capture.wait(deadline_s, wait_for_eof=False, **activity)
            rc: int | None = proc.returncode
        except subprocess.TimeoutExpired:
            expired, rc = True, None
            if not require_tree_exit:
                _kill_tree(proc, job, capture)
                job = None
        if not require_tree_exit and not expired:
            _kill_tree(proc, job, capture)
            job = None
    except BaseException as exc:
        native_exit = (
            proc.poll() if not expired and (require_tree_exit or isinstance(exc, OutputRelayExitError))
            else None
        )
        relay_error = relay_failure(exc, native_exit)
        if require_tree_exit:
            try:
                _settle_strict_tree(proc, job, capture)
            except BaseException as cleanup_error:
                cleanup_relay = relay_failure(cleanup_error, native_exit)
                failure = InstallerCleanupError(
                    f"process-tree cleanup unverified: {cleanup_relay or cleanup_error}",
                    process=proc, job=job,
                )
                add_note = getattr(failure, "add_note", None)
                if callable(add_note):
                    add_note(f"cleanup failed after {type(exc).__name__}: {exc}")
                job = None
                raise failure from exc
        else:
            _kill_tree(proc, job, capture)
        job = None
        if capture is not None:
            try:
                deliver_output()
            except BaseException as delivery_error:
                add_note = getattr(exc, "add_note", None)
                if callable(add_note):
                    add_note(f"deferred output delivery failed: {delivery_error}")
        if native_write_deadline is not None:
            from agent_procutil.job_activity import JobActivityError

            if isinstance(exc, JobActivityError):
                raise InstallerActivityError(
                    f"native write observation failed after verified cleanup: {exc}",
                ) from exc
        if require_tree_exit and isinstance(exc, OSError):
            raise InstallerCleanupError(
                f"installer output failed after verified cleanup: {relay_error or exc}",
            ) from exc
        if relay_error is not None:
            raise relay_error from exc
        raise
    else:
        if require_tree_exit:
            try:
                _settle_strict_tree(proc, job, capture)
            except BaseException as exc:
                settlement_relay = relay_failure(exc, rc)
                failure = InstallerCleanupError(
                    f"process-tree cleanup unverified: {settlement_relay or exc}", process=proc, job=job,
                )
                job = None
                raise failure from exc
            job = None
    finally:
        if job is not None:
            # Everything the installer left behind dies with it; daemons it
            # started have broken away.
            job.close()
        if launch is not None and capture is not None:
            try:
                launch.output_prefix = capture.diagnostic_prefix()
                if stderr_tail := capture.diagnostic_stderr_tail():
                    launch.output_prefix["stderr_tail"] = stderr_tail
            except Exception:
                # Optional evidence never overrides the installer or cleanup result.
                pass
    deliver_output()
    if rc == _WATCHDOG_EXIT and os.name != "nt" and not contained_test_mode():
        _sweep_exited_session(proc)
    if output_fd is None:
        for name, decoder in decoders.items():
            tail = decoder.decode(b"", final=True)
            if log is not None:
                if pending[name] or tail:
                    log((pending[name] + tail).rstrip("\r"))
            elif tail:
                inherited[name].write(tail)
                inherited[name].flush()
    deployed = receipt() if receipt is not None else None
    status, complete = _judge(rc, expired, target_version, deployed)
    return InstallerRun(status, rc, deployed, complete, time.monotonic() - started)
