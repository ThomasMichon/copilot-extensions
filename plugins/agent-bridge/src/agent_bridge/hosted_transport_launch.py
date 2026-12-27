"""Session-Host custody primitives for local command transports.

Command targets whose agent runs unelevated on the bridge's own machine
(local ``spawn_command`` providers) start as the child of a **local** Session
Host instead of a bridge-owned process, so that a bridge restart, cutover or
drain detaches and reattaches them like any other hosted session. A Session
Host runs on the machine of the agent it hosts, with that agent's privilege,
and never runs ``ssh``: machine-mesh SSH and CodeSpace targets reach their
agent through a Host on the target machine, and an elevated agent runs under
an elevated Session Host that the bridge connects to directly, never as the
child of an unelevated local Host. This module holds the custody pieces such
a launch needs: the child environment overlay, positive exit evidence,
retirement of a hosted launch, the launch custody and hosted stderr log
retention. Its handling of a sudo-wrapped child predates that direction.

Custody model (see ``docs/architecture.md``, "Hosted transport custody"):

* **One identity source.** The Host and its child are identified only by the
  start tokens captured when each was created (by the launcher and by the
  Host, carried through ``PinnedSpawnedHost`` and the Host record), never re-read
  from ``/proc`` later and treated as authoritative.
* **The owner stops the tree.** The bridge sends one SIGTERM, bound to the
  pinned Host (a pidfd or verified handle), and the Host stops its own child
  tree -- its process group, or its kill-on-close job on Windows. The bridge
  never enumerates or signals the child, a descendant or a group.
* **Tri-state outcomes.** Each member is confirmed gone, awaiting its signalled
  Host, or pending (unknown, failed, refused, unreadable). Only confirmed-gone
  retires anything.
* **Write-ahead obligation.** A launch's members are held in the durable
  cleanup ledger, and an index record still naming the launch is marked
  ``retiring``, before the signal; no signal is sent while that marker cannot
  be committed. The record is retired only once the whole launch is gone,
  matched by launch nonce plus pinned token, off the event loop. A launch
  that cannot be confirmed stays held and its session's relaunch is refused.
* **Shielded launch.** A launch completes and is retained even when its caller
  is cancelled, so a cancelled start never orphans a Host.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import json
import logging
import os
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from agent_remote_driver.session_host.child_io import (
    CHILD_ENV_UNSET_ENV, CHILD_STDERR_LOG_ENV, env_key, stderr_tail as _read_stderr_tail,
)
from agent_remote_driver.session_host.startup_admission import StartupHandoff

from . import hosted_cleanup_pending
from .session_host.local_spawner import LocalSpawner
from .session_host.pinned_host import pinned_identities
from .session_host.spawner import LaunchInterrupted

if TYPE_CHECKING:
    from .session_host.spawner import SpawnedHost
    from .session_manager import SessionManager

log = logging.getLogger(__name__)


def launch_overlay(env: Mapping[str, str] | None) -> dict[str, str]:
    """The Host launch overlay that gives a transport child exactly ``env``.

    ``None`` inherits the Host's environment, so the overlay is empty. A
    mapping -- including an empty one, which inherits nothing -- is the
    child's complete environment: the Host overlays it on its own
    environment, so every inherited name it does not supply (the bridge's
    virtualenv and credentials, descriptor state) is listed for the Host to
    unset in the child.
    """
    if env is None:
        return {}
    overlay = dict(env)
    unset = unset_names(os.environ, overlay)
    if unset:
        overlay[CHILD_ENV_UNSET_ENV] = json.dumps(unset)
    return overlay


def host_child_env(
    env: Mapping[str, str] | None, session_id: str, *, complete: bool,
) -> dict[str, str]:
    """The overlay every Session Host child launch hands its Host.

    ``complete`` marks ``env`` as the child's whole environment (a local
    copilot launch), so it becomes a :func:`launch_overlay`; otherwise ``env``
    is already an overlay -- a prepared transport launch carrying its own
    unset list, or a far-side child that inherits the far side. Either way the
    child is tagged with its bridge session id, and the unset list never names
    a variable the overlay supplies.
    """
    overlay = launch_overlay(env) if complete else dict(env or {})
    overlay["AGENT_BRIDGE_SESSION_ID"] = session_id
    return settle_unset(overlay)


def settle_unset(overlay: dict[str, str]) -> dict[str, str]:
    """Drop from ``overlay``'s unset list every name the overlay supplies."""
    if CHILD_ENV_UNSET_ENV in overlay:
        names = json.loads(overlay[CHILD_ENV_UNSET_ENV])
        overlay[CHILD_ENV_UNSET_ENV] = json.dumps(unset_names(names, overlay))
    return overlay


def unset_names(names: Iterable[str], supplied: Iterable[str]) -> list[str]:
    """The ``names`` a child must not inherit because ``supplied`` lacks them.

    Names match by the Host's own rule (case-insensitively on Windows), so an
    ambient ``PATH`` is not listed when the launch supplies ``Path`` -- the
    Host would otherwise unset the supplied value too.
    """
    keys = {env_key(name) for name in supplied}
    return sorted({name for name in names if env_key(name) not in keys})


def exit_evidence(pid: int) -> bool | None:
    """Whether ``pid`` has exited: ``True`` confirmed, ``False`` running, ``None`` unknown.

    Only positive evidence confirms an exit -- the kernel reports no such
    process, or a zombie awaiting its reap. A process this frontend cannot
    inspect (another user's, a hidden ``/proc`` entry, an access-denied
    handle) is unknown, never exited: cleanup custody fails closed.
    """
    if sys.platform == "win32":
        return _windows_exit_evidence(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass  # It exists, as another user.
    except OSError:
        return None
    if not sys.platform.startswith("linux"):
        return False
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as handle:
            stat = handle.read()
    except OSError:
        # The pid exists but its entry is unreadable or hidden (hidepid).
        return None
    state = stat.rpartition(")")[2].split()[:1]
    return state == ["Z"] if state else None


def _windows_exit_evidence(pid: int) -> bool | None:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        # ERROR_INVALID_PARAMETER: no such process. Access denied is unknown.
        return True if ctypes.get_last_error() == 87 else None
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return None
        return code.value != 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _process_gone(pid: int) -> bool:
    """Whether ``pid`` is confirmed to have exited (unknown is not gone)."""
    return exit_evidence(pid) is True


# A sudo-wrapped elevated child runs as another user, so the bridge may not be
# allowed to signal it (POSIX EPERM). Killing its Host closes the child's
# stdin instead, and the agent exits on EOF; allow it longer than a SIGKILL.
ELEVATED_EXIT_GRACE_S = 5.0
_REAP_GRACE_S = 2.0


def is_hosted_transport(rec: Any) -> bool:
    """Whether a Host index record is a local hosted command transport."""
    extra = getattr(rec, "extra", None)
    return (
        getattr(rec, "boundary", "local") == "local" and isinstance(extra, dict)
        and bool(extra.get("hosted_transport")) and isinstance(getattr(rec, "child_pid", None), int)
    )


def hosted_reap_authorized(rec: Any) -> bool:
    """Whether a hosted record may be reaped on a liveness verdict.

    Neither failing to reach a Host nor failing to query it is evidence that
    its launch ended: a refused connection, an initialization timeout or a
    denied process query (``pid_alive`` reads that as dead on Windows) can
    all leave a live Host and child, and their reap would SIGTERM them. Only
    a committed ``retiring`` decision or positive, pinned exit evidence --
    the Host's (its child then needs custody without any signal) or the
    child's (the launch is over) -- authorizes it; an unreadable process
    stays unknown. Reads process state, so an async caller runs it off the
    event loop.
    """
    extra = getattr(rec, "extra", None)
    if not isinstance(extra, dict):
        return False
    if extra.get("retiring") is True:
        return True
    for pid, start in (
        (getattr(rec, "host_pid", None), extra.get("host_process_start")),
        (getattr(rec, "child_pid", None), extra.get("child_process_start")),
    ):
        if isinstance(pid, int) and hosted_cleanup_pending.exited(pid, start):
            return True
    return False


def signal_pinned(pid: int, start: str | None) -> str:
    """SIGTERM ``pid`` only while it is the process its creation token pins.

    The signal is bound to ``start`` through
    ``zdd.diagnostics.terminate_pid_if_identity`` (a pidfd on Linux, the
    verified process handle on Windows); where the platform has no such
    primitive (macOS) a single SIGTERM follows a fresh token check. Never a
    group, a descendant or SIGKILL. Returns ``"signalled"``, ``"refused"``
    (no pinned identity, or the pid now names another process) or
    ``"failed"`` (the handle or signal could not be used; its member stays
    pending).
    """
    from zdd.diagnostics import process_start_time, terminate_pid_if_identity

    if not pid or not start:
        return "refused"
    outcome = terminate_pid_if_identity(pid, start)
    method = str(outcome.get("method") or "")
    if method in {"pidfd", "windows-verified-handle"}:
        return "signalled" if outcome.get("killed") else "failed"
    if method in {"identity-unavailable", "pidfd-identity-mismatch", "windows-handle-identity-mismatch"}:
        return "refused"
    if method != "pidfd-unavailable":
        return "failed"
    if process_start_time(pid) != start:
        return "refused"
    import signal

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return "refused"
    except OSError:
        return "failed"
    return "signalled"


@dataclass(frozen=True)
class HostedRetirement:
    """The outcome of retiring one hosted launch.

    ``members`` maps each member (``host``, ``child`` and, when the Host led
    one, its process ``group``) to ``"gone"`` (confirmed), ``"awaiting"``
    (its Host was signalled; exit not yet seen) or ``"pending"`` (unknown,
    unsignalled or unreadable). ``signalled``/``failed``/``refused`` report
    what happened to the one signal the bridge may send, to the pinned Host.
    Only :attr:`gone` permits retiring the launch's records.
    """

    members: Mapping[str, str]
    pids: Mapping[str, int] = field(default_factory=dict)
    signalled: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)
    refused: list[int] = field(default_factory=list)
    held_durably: bool = False
    ledger_settled: bool = False

    @property
    def gone(self) -> bool:
        return all(status == "gone" for status in self.members.values())

    @property
    def held(self) -> list[int]:
        """The pids of every member that may still run against the session."""
        return [self.pids[name] for name, status in self.members.items() if status != "gone"]


def retire_launch(
    session_id: str, nonce: str, *, host: tuple[int, str | None],
    child: tuple[int, str | None], group_leader: bool = False, elevated: bool = False,
    earlier_stop: str | None = None, grace: float | None = None, signal: bool = True,
    record_durable: bool = True,
) -> HostedRetirement:
    """Stop one hosted launch through its Host and confirm what is gone.

    The launch's members are held durably first (write-ahead); then the
    pinned Host alone is sent SIGTERM, on which it stops its own child tree
    (its process group, its child) before exiting. The bridge never signals
    the child, a descendant or the group. Each member is then confirmed by
    positive evidence within the exit grace. Only a launch whose every member
    is confirmed gone releases its hold; a failed hold leaves the caller's
    index record as the obligation. Blocking: run it off the event loop.

    ``record_durable=False`` -- no index record names the launch yet (a start
    that failed before registration) -- makes the cleanup hold the only
    durable intent: when it cannot be written (the ledger is busy or the
    write fails) nothing is signalled and the members are observed once, so
    an inconclusive stop never runs without a durable obligation and the
    caller keeps its custody pending for a later attempt.

    ``earlier_stop`` is the outcome of a previous attempt's Host signal. A
    retry after ``"signalled"`` or ``"refused"`` only re-observes the
    members and sends nothing; only a signal that ``"failed"`` (none was
    delivered) is attempted again. ``grace`` overrides the exit grace (``0``
    observes the members once without waiting). ``signal=False`` -- the
    caller could not commit its retiring marker first -- holds and observes
    the members once but sends nothing, so a later attempt signals.
    """
    (host_pid, host_start), (child_pid, child_start) = host, child
    group = host_pid if group_leader and host_start else 0
    pids = {"host": host_pid, "child": child_pid, **({"group": group} if group else {})}
    try:
        hosted_cleanup_pending.hold(
            session_id, nonce, [(host_pid, host_start), (child_pid, child_start)],
            [(group, str(host_start))] if group else [], elevated=elevated,
        )
        held_durably = True
    except hosted_cleanup_pending.HostedLedgerBusyError:
        held_durably = False
        if not record_durable:
            signal = False
            log.info("Session %s: hosted cleanup ledger busy; deferring the Host stop",
                     session_id)
        else:
            log.warning("Session %s: hosted cleanup ledger busy; stopping the launch "
                        "with its Host record as the obligation", session_id)
    except OSError:
        held_durably = False
        if record_durable:
            log.warning(
                "Session %s: could not record its hosted launch before stopping it; "
                "its Host record stays until every member is confirmed gone",
                session_id, exc_info=True,
            )
        else:
            signal = False
            log.warning(
                "Session %s: could not record its unregistered hosted launch; "
                "its Host is not signalled until a cleanup hold is written",
                session_id, exc_info=True,
            )

    def statuses() -> dict[str, str]:
        found = {"host": hosted_cleanup_pending.exited(host_pid, host_start)}
        if found["host"]:
            # Clear the zombie a Host we parented leaves behind: until it is
            # reaped it keeps its process group alive.
            _reap_original_host(host_pid, host_start)
        found["child"] = hosted_cleanup_pending.exited(child_pid, child_start)
        if group:
            found["group"] = hosted_cleanup_pending.group_gone(group, str(host_start))
        return {name: "gone" if gone else "pending" for name, gone in found.items()}

    if hosted_cleanup_pending.exited(host_pid, host_start):
        outcome = "gone"
    elif earlier_stop in {"signalled", "refused"}:
        outcome = earlier_stop
    elif not signal:
        outcome = "deferred"
    else:
        outcome = signal_pinned(host_pid, host_start)
    if grace is None:
        grace = 0.0 if outcome == "deferred" else ELEVATED_EXIT_GRACE_S if elevated else _REAP_GRACE_S
    deadline = time.monotonic() + grace
    members = statuses()
    while "pending" in members.values() and time.monotonic() < deadline:
        time.sleep(0.05)
        members = statuses()
    if outcome == "signalled" and members["host"] != "gone":
        # The Host may still be stopping its tree; nothing is gone until seen.
        members = {name: "awaiting" if status != "gone" else status for name, status in members.items()}
    retired = HostedRetirement(
        members, pids,
        signalled=[host_pid] if outcome == "signalled" else [],
        failed=[host_pid] if outcome == "failed" else [],
        refused=[host_pid] if outcome == "refused" else [],
        held_durably=held_durably,
    )
    if retired.gone:
        retired = replace(retired, ledger_settled=hosted_cleanup_pending.release(session_id, nonce))
    else:
        log.warning(
            "Session %s: hosted launch not confirmed gone (%s; Host signal %s); "
            "it stays held and a relaunch is refused until it exits",
            session_id, members, outcome,
        )
    return retired


def _reap_original_host(pid: int, start: str | None) -> None:
    """Reap the Host's zombie only while ``pid`` still names that Host.

    A zombie keeps its pid allocated, so a pid that now names a different
    process means the original Host was already reaped, and a numeric
    ``waitpid`` could consume another child's exit status instead. On Linux
    the pid is pinned with a pidfd, its start identity is checked, and the
    reap goes through that pidfd. Elsewhere the pid is reaped unless its
    identity is readable and names a different process (a zombie's identity
    may not be readable there). A Host recorded without an identity is left
    to its parent: nothing proves the pid is still the Host.
    """
    if sys.platform == "win32" or not start:
        return
    from agent_remote_driver.session_host.osutil import reap_zombie
    from zdd.diagnostics import process_start_time

    pidfd_open = getattr(os, "pidfd_open", None)
    by_pidfd = getattr(os, "P_PIDFD", None)
    if callable(pidfd_open) and by_pidfd is not None:
        try:
            fd = pidfd_open(pid)
        except ProcessLookupError:
            return
        except OSError:
            fd = None
        if fd is not None:
            try:
                if process_start_time(pid) == start:
                    with contextlib.suppress(ChildProcessError, OSError):
                        os.waitid(by_pidfd, fd, os.WEXITED | os.WNOHANG)
            finally:
                os.close(fd)
            return
    current = process_start_time(pid)
    if current is None or current == start:
        reap_zombie(pid, attempts=1)


def _record_identity(rec: Any) -> tuple[tuple[int, str | None], tuple[int, str | None], bool]:
    extra = getattr(rec, "extra", None) or {}
    host_start, child_start = extra.get("host_process_start"), extra.get("child_process_start")
    return (
        (rec.host_pid, host_start if isinstance(host_start, str) else None),
        (rec.child_pid, child_start if isinstance(child_start, str) else None),
        extra.get("host_group_leader") is True,
    )


def retire_hosted_record(
    rec: Any, *, grace: float | None = None,
) -> HostedRetirement:
    """Retire a hosted transport record's launch by its retained identities.

    Uses the creation-pinned tokens and launch nonce the record carries. The
    index record itself is the caller's, and may be retired only when the
    result is :attr:`HostedRetirement.gone` (see :func:`retire_index_record`
    and :func:`same_launch`). ``grace`` is passed to :func:`retire_launch`.
    Blocking (ledger lease, disk, exit wait): run it off the event loop.
    """
    host, child, group_leader = _record_identity(rec)
    extra = getattr(rec, "extra", None) or {}
    return retire_launch(
        rec.session_id, str(getattr(rec, "nonce", "") or ""), host=host, child=child,
        group_leader=group_leader, elevated=extra.get("elevated") is True, grace=grace,
    )


def same_launch(record: Any, nonce: str, host_pid: int, host_start: str | None) -> bool:
    """Whether an index record still names exactly this launch's Host."""
    extra = getattr(record, "extra", None) or {}
    return (
        getattr(record, "boundary", "local") == "local"
        and str(getattr(record, "nonce", "") or "") == nonce
        and record.host_pid == host_pid and extra.get("host_process_start") == host_start
    )


def exact_hosted_index_record(record: Any, spawned: SpawnedHost) -> bool:
    host_start, child_start, _ = pinned_identities(spawned)
    return bool(
        record is not None and host_start and child_start
        and same_launch(record, spawned.nonce, spawned.host_pid, host_start)
        and record.child_pid == spawned.child_pid
        and (record.extra or {}).get("child_process_start") == child_start
        and (not getattr(spawned, "host_group_leader", False)
             or (record.extra or {}).get("host_group_leader") is True)
    )


def wait_gone(pids: list[int], timeout: float, starts: Mapping[int, str | None] | None = None) -> bool:
    """Block until every pid in ``pids`` is confirmed gone, at most ``timeout`` s.

    With ``starts``, a pid also counts as gone once it positively carries a
    different identity than its recorded one; evidence that cannot be read
    keeps waiting.
    """
    from .hosted_cleanup_pending import exited

    known = starts or {}
    deadline = time.monotonic() + timeout
    while True:
        if all(exited(pid, known.get(pid)) for pid in pids if pid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def mark_index_retiring(
    index: Any, session_id: str, matches: Callable[[Any], bool],
) -> Literal["marked", "absent"] | None:
    """Commit a ``retiring`` marker on this launch's Host record before a signal.

    The write-ahead step of stopping a launch: a strict read under the index's
    cross-process lock, then the launch fence rewrites a record that still
    matches this launch with ``extra["retiring"]``, so a restarted bridge
    finishes the retirement instead of reattaching a Host being stopped.
    Returns ``"marked"`` once a record naming this launch carries the marker
    (committed now or earlier) and ``"absent"`` when there is no index or no
    record names this launch -- its durable cleanup hold is then the only
    intent, so the caller signals only once that hold is written. Returns
    ``None`` when the index cannot be read or the marker cannot be
    committed; the caller then sends nothing.
    Blocking (index lock, disk): run it off the event loop.
    """
    if index is None:
        return "absent"
    from .session_host.host_index import HostIndexFenceError

    for attempt in range(2):
        try:
            current = index.admit(session_id)
            if current is None or not matches(current):
                return "absent"
            extra = dict(current.extra or {})
            if extra.get("retiring") is True:
                return "marked"
            extra["retiring"] = True
            index.fenced_launch(session_id, current, replacement=replace(current, extra=extra))
            return "marked"
        except HostIndexFenceError as exc:
            if exc.reason == "superseded" and attempt == 0:
                continue  # Re-read: a record that no longer names this launch needs no marker.
            failure: object = exc.reason
        except Exception as exc:
            failure = exc
        log.warning(
            "Could not mark session %s's Host record retiring (%s); its Host is not signalled yet",
            session_id, failure,
        )
        return None
    return None


def retire_index_record(index: Any, session_id: str, matches: Callable[[Any], bool]) -> bool | None:
    """Remove a session's Host record only while it is still the matched one.

    The strict read, the match and the removal share the index's
    cross-process lock, so a Host another bridge generation registered for
    the session meanwhile keeps its record. Returns ``None`` when no record
    exists, ``True`` once the matched record is removed, and ``False`` when
    the slot holds another Host or the index could not be read (unreadable is
    never absent). Callers retire only a launch whose processes are confirmed
    gone, so the removal declares a verified stop (even for a record marked
    ``retiring``). Blocking (index lock, disk): run it off the event loop.
    """
    if index is None:
        return None
    try:
        retired: bool | None = index.retire_matching(session_id, matches, confirmed_stop=True)
        return retired
    except Exception:
        log.warning("Could not settle session %s's Host index record", session_id, exc_info=True)
        return False


class HostedLaunchCustody(LocalSpawner):
    """A local Host spawner that keeps custody of what it launched.

    A failed or cancelled start must not orphan the Host and its transport
    child, including a Host whose launch finished after the caller was
    cancelled (:meth:`LocalSpawner.spawn` holds the cancellation until the
    launch ends and hands this custody the Host it started);
    :meth:`reap` retires exactly the launch this spawner started, by the
    identities pinned when it was created.
    """

    def __init__(self, *, index_path: str | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        # The Host index whose live records name the stderr logs pruning keeps.
        self.index_path = index_path
        self._startup_handoff: StartupHandoff | None = None
        self.startup_recovery_owns = False
        self.spawned: SpawnedHost | None = None
        # Only a completed reap is final; an unfinished one is retried.
        self.reaped: dict[str, Any] | None = None
        self._pending_reap: dict[str, Any] | None = None
        self._retired: HostedRetirement | None = None
        self._closed = False
        # The connector's ACP streams and socket, closed by a reap.
        self._connection: list[Any] = []
        # A sudo-wrapped child runs as another user and exits on its stdin
        # EOF once its Host is gone; its retirement waits the longer grace.
        self.elevated = False
        # Transport children (ssh clients, provider commands) keep a bounded
        # private stderr log; a local copilot child's stderr stays discarded.
        self.capture_stderr = False
        self.stderr_log: str | None = None

    def stderr_tail(self, lines: int = 10) -> str:
        """The newest lines the transport child wrote to stderr."""
        return _read_stderr_tail(self.stderr_log, lines)

    async def prepare_stderr(self, session_id: str) -> None:
        if self.capture_stderr and self.stderr_log is None:
            self.stderr_log = await asyncio.to_thread(
                _new_stderr_log, session_id, self.index_path,
            )

    async def spawn(self, child_argv: list[str], **kwargs: Any) -> SpawnedHost:
        if self._startup_handoff is not None:
            raise RuntimeError("Previous local Host startup handoff is unsettled")
        env = settle_unset(dict(kwargs.get("env") or {}))
        await self.prepare_stderr(str(kwargs.get("session_id") or "session"))
        if self.stderr_log is not None:
            env[CHILD_STDERR_LOG_ENV] = self.stderr_log
        if kwargs.get("cwd"):
            # Every path handed to the Host is absolute: it resolves them
            # from its own working directory, not this frontend's.
            kwargs["cwd"] = os.path.abspath(kwargs["cwd"])
        kwargs["env"] = env
        handoff = StartupHandoff()
        self._startup_handoff = handoff
        try:
            # Held through any cancellation, a direct one of this task too.
            spawned = await super().spawn(child_argv, startup_handoff=handoff, **kwargs)
        except LaunchInterrupted as interrupted:
            self.spawned = interrupted.spawned
            if self.spawned is None:
                self._close_startup_handoff()
            raise
        except BaseException:
            self._close_startup_handoff()
            raise
        self.spawned = spawned
        return spawned

    def registration_writer(self, record: Any) -> int | None:
        handoff, spawned = self._startup_handoff, self.spawned
        if handoff is None:
            return None
        host_start, child_start, _ = pinned_identities(spawned) if spawned is not None else (None, None, False)
        if (
            spawned is None or record is None or not host_start or not child_start
            or record.child_pid != spawned.child_pid
            or record.extra.get("child_process_start") != child_start
            or not same_launch(record, spawned.nonce, spawned.host_pid, host_start)
        ):
            raise RuntimeError("Startup registration requires the original creation-pinned Host and child")
        return handoff.writer

    def registered(self) -> None:
        self._close_startup_handoff()

    def defer_startup_recovery(self) -> None:
        self.startup_recovery_owns = True
        self.registered()

    def _close_startup_handoff(self) -> None:
        if self._startup_handoff is not None:
            handoff, self._startup_handoff = self._startup_handoff, None
            handoff.close()

    def launch_identity(self, spawned: Any) -> dict[str, Any]:
        """The identities pinned when ``spawned`` was created, if ours."""
        if spawned is None or spawned is not self.spawned:
            return {}
        host_start, child_start, group_leader = pinned_identities(spawned)
        return {
            "host_process_start": host_start,
            "child_process_start": child_start,
            "host_group_leader": group_leader,
            **({"elevated": True} if self.elevated else {}),
        }

    async def reap(self, manager: SessionManager, session_id: str, reason: str) -> dict[str, Any] | None:
        """Stop this launch through its Host; retire its records only once gone.

        Only a completed reap (every member confirmed gone and the index
        record settled) is cached. An unfinished one is returned uncached, so
        a later call re-observes the members and retries the conditional
        index retirement -- without signalling the Host again once it was
        signalled. Before any signal, an index record still naming this
        launch is marked ``retiring`` (:func:`mark_index_retiring`); while
        that cannot be committed nothing is signalled and the result reports
        ``index_pending``: a later call retries, and meanwhile the durable
        hold refuses the session's relaunch until every member is seen to
        exit. Closing the frontend does not stop the Host: under the ``acp``
        lifetime policy it never self-reaps on a lost frontend. A launch no index record names yet (a
        start that failed before registration) is signalled only once its
        cleanup hold is written. The blocking steps run in one worker that a
        cancelled caller still waits for; its outcome is kept, the retained
        connection closed, and only then is the cancellation re-raised. The
        connector's ACP streams and socket (:meth:`retain_connection`) are
        closed after every attempt, the Host is never sent TERMINATE. The
        session's bridge lock is never removed here: a marker
        is keyed by session, not launch, so removing it could delete a
        replacement launch's live marker; a dead launch's marker is already
        ignored by its readers.
        """
        spawned = self.spawned
        if spawned is None:
            return None
        if self.startup_recovery_owns:
            if await self._close_connection():
                raise asyncio.CancelledError
            return None
        if self.reaped is not None:
            return self.reaped
        log.info(
            "Reaping hosted transport for session %s (host pid=%s, child pid=%s): %s",
            session_id, spawned.host_pid, spawned.child_pid, reason,
        )
        host_start, child_start, group_leader = pinned_identities(spawned)
        index = getattr(manager, "_host_index", None)

        def matches(record: Any) -> bool:
            return exact_hosted_index_record(record, spawned)

        def retire() -> tuple[HostedRetirement, bool, bool | None]:
            # The marker, the hold, the one signal and the index settlement
            # run in a single worker so a cancelled caller never observes a
            # half-finished sequence.
            retired = self._retired
            marked: bool = True
            if retired is not None and retired.gone and not retired.ledger_settled:
                retired = replace(
                    retired, ledger_settled=hosted_cleanup_pending.release(session_id, spawned.nonce),
                )
                self._retired = retired
            if retired is None or not retired.gone:
                earlier = _stop_outcome(retired)
                durable = True
                if earlier in {None, "failed"}:
                    # A signal may be sent: commit the retiring marker first.
                    mark = mark_index_retiring(index, session_id, matches)
                    marked, durable = bool(mark), mark == "marked"
                retired = retire_launch(
                    session_id, spawned.nonce,
                    host=(spawned.host_pid, host_start), child=(spawned.child_pid, child_start),
                    group_leader=group_leader, elevated=self.elevated,
                    earlier_stop=earlier, signal=marked, record_durable=durable,
                )
                self._retired = retired
            settled = retire_index_record(index, session_id, matches) if retired.gone and retired.ledger_settled else False
            return retired, marked, settled

        # A bare executor future, never a Task (see ``_reap_launch``): a
        # cancelled caller still waits for the worker, so its launch lock is
        # never released while the worker may write the hold or signal.
        loop = asyncio.get_running_loop()
        work = loop.run_in_executor(None, functools.partial(contextvars.copy_context().run, retire))
        interrupted = False
        while not work.done():
            try:
                await asyncio.wait({work})
            except asyncio.CancelledError:
                interrupted = True
        outcome = None if work.cancelled() or work.exception() is not None else work.result()
        result: dict[str, Any] | None = None
        if outcome is not None:
            retired, marked, settled = outcome
            result = {
                "pid": spawned.child_pid, "host_pid": spawned.host_pid, "reaped": retired.gone,
                **({} if retired.gone else {"cleanup_pending": True, "members": dict(retired.members)}),
                **({"index_pending": True} if (settled is False if retired.gone else not marked) else {}),
                **({"signal_failed": retired.failed} if retired.failed else {}),
                **({"identity_refused": retired.refused} if retired.refused else {}),
            }
            if retired.gone and settled is not False:
                self.reaped, self._pending_reap = result, None
                self._close_startup_handoff()
            else:
                self._pending_reap = result
        # Only after the intent is recorded are the connector's streams and
        # socket (never a TERMINATE) and the Host's forwards closed, so a
        # deferred retirement still disconnects. Disconnecting does not stop
        # the Host (the acp lifetime policy has no disconnect reap); the
        # recorded intent drives the retried stop.
        interrupted = await self._close_connection() or interrupted
        if interrupted:
            raise asyncio.CancelledError
        if result is None:
            work.result()  # Re-raise the worker's own failure.
        return result

    def retain_connection(self, closeable: Any) -> None:
        """Keep a connector-owned stream or socket so :meth:`reap` closes it."""
        self._connection.append(closeable)

    async def _close_connection(self) -> bool:
        """Close the retained connection (newest first) and the Host's forwards, once.

        Each close runs to completion even if the caller is cancelled
        meanwhile; returns whether it was.
        """
        closers = [getattr(c, "aclose", None) or c.close for c in reversed(self._connection)]
        self._connection.clear()
        if not self._closed and self.spawned is not None:
            self._closed = True
            closers.append(self.spawned.aclose)
        interrupted = False
        for close in closers:
            task = asyncio.ensure_future(close())
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    interrupted = interrupted or not task.cancelled()
                except Exception:
                    break
            if task.done() and not task.cancelled():
                task.exception()  # Retrieved: a failed close is best-effort.
        return interrupted

    @property
    def cleanup_pending(self) -> bool:
        """Whether a reaped launch left processes not yet seen to exit."""
        return bool(self._pending_reap and self._pending_reap.get("cleanup_pending"))


def _stop_outcome(retired: HostedRetirement | None) -> str | None:
    """The outcome of an earlier attempt's one Host signal, if any."""
    if retired is None:
        return None
    if retired.signalled:
        return "signalled"
    if retired.refused:
        return "refused"
    return "failed" if retired.failed else None


_STDERR_LOG_RETENTION_SECONDS = 7 * 24 * 3600


def _retained_stderr_logs(index_path: str | None) -> set[str] | None:
    """Stderr logs a recorded Host may still write (``None`` when unknown).

    A quiet live session's log keeps its old modification time while its
    Host still holds it open, so a log stays until its record is retired.
    """
    if index_path is None:
        return None
    from pathlib import Path

    from .session_host.host_inventory import read_inventory

    try:
        inventory = read_inventory(Path(os.path.abspath(index_path)))
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        return None
    logs = ((record.extra or {}).get("stderr_log") for record in inventory.records)
    return {os.path.abspath(log) for log in logs if isinstance(log, str)}


def _new_stderr_log(session_id: str, index_path: str | None = None) -> str:
    """A private, uniquely named stderr log for one hosted transport child.

    The Host bounds each log's size; launches prune logs older than a week so
    a detached session's diagnostics outlive a bridge restart without
    accumulating forever. A log a live Host record still names is never
    pruned, and nothing is pruned while the index cannot be read.
    """
    import secrets
    from pathlib import Path

    from .config import config_dir

    # The Host starts in its own directory, so a relative config root (for
    # example AGENT_BRIDGE_CONFIG_DIR=state) must be anchored here first.
    directory = Path(os.path.abspath(config_dir())) / "hosted-stderr"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    cutoff = time.time() - _STDERR_LOG_RETENTION_SECONDS
    retained = _retained_stderr_logs(index_path)
    if retained is not None:
        for old in directory.glob("*.log"):
            if str(old) in retained:
                continue
            with contextlib.suppress(OSError):
                if old.stat().st_mtime < cutoff:
                    old.unlink()
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in session_id)[:64]
    return str(directory / f"{safe}-{secrets.token_hex(4)}.log")

