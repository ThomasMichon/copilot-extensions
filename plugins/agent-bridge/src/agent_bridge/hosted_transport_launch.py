"""Session-Host custody primitives for SSH and command transports.

Machine-mesh SSH targets and command targets (``spawn_command`` providers,
sudo-wrapped elevated launches and the elevated sub-daemon relay) are moving
from a bridge-owned process to the child of a **local** Session Host, so that a
bridge restart, cutover or drain detaches and reattaches them like any other
hosted session. This module holds the custody pieces such a launch needs,
before any launch path uses them: the child environment overlay, positive exit
evidence, identity-bound termination and retirement of a hosted process tree,
the launch custody that records start tokens at spawn, and hosted stderr log
retention.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from agent_remote_driver.session_host.child_io import (
    CHILD_ENV_UNSET_ENV, CHILD_STDERR_LOG_ENV, env_key, stderr_tail as _read_stderr_tail,
)

from . import hosted_cleanup_pending
from .session_host.local_spawner import LocalSpawner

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
    """Whether a Host index record is a local hosted SSH/command transport."""
    extra = getattr(rec, "extra", None)
    return (
        getattr(rec, "boundary", "local") == "local" and isinstance(extra, dict)
        and bool(extra.get("hosted_transport")) and isinstance(getattr(rec, "child_pid", None), int)
    )


def _signal_denied(pid: int) -> bool:
    """Whether ``pid`` runs as another user, so this process may not signal it.

    Always ``False`` on Windows, where an elevated session runs through the
    user-level relay rather than a sudo-wrapped child.
    """
    if sys.platform == "win32":
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return False


def terminate_retained(pid: int, expected_start: str | None) -> str:
    """Terminate ``pid`` only while it is still the process that was retained.

    The signal is bound to the recorded start-time token through
    ``zdd.diagnostics.terminate_pid_if_identity``: a stale or reused pid, or
    one whose identity was never recorded, is refused. Only where the platform
    has no identity-bound primitive at all (no pidfd, e.g. macOS) does a
    start-time-checked plain kill stand in. Returns the outcome method.
    """
    from zdd.diagnostics import process_start_time, terminate_pid_if_identity

    method = str(terminate_pid_if_identity(pid, expected_start).get("method") or "")
    if method != "pidfd-unavailable":
        return method
    if not expected_start or process_start_time(pid) != expected_start:
        return "start-time-mismatch"
    from agent_remote_driver.session_host.osutil import kill_pid

    kill_pid(pid, force=True)
    return "start-time-checked-kill"


# Outcomes of :func:`terminate_retained` where the pid was no longer (or could
# not be proven to be) the retained process, so it was left alone.
_IDENTITY_REFUSALS = frozenset({
    "identity-unavailable", "pidfd-identity-mismatch", "start-time-mismatch",
    "windows-handle-identity-mismatch", "windows-handle-start-time-unavailable",
})


def _tree_census(pid: int, expected_start: str | None) -> list[tuple[int, str | None, bool]]:
    """One snapshot of ``pid``'s tree: ``(pid, start token, signal denied)``.

    The descendants are taken only while ``pid`` is still the retained
    process; otherwise ``pid`` alone is returned, for its signal to be
    refused. Each member's start token comes from the same ``/proc`` read that
    made it a member (:mod:`.hosted_process_census`), so a descendant that
    exits and whose pid is reused before its turn is refused rather than
    signalled. Blocking ``/proc`` work: run it off the event loop.
    """
    from . import hosted_process_census as census

    processes = census.snapshot()
    if processes:
        root = processes.get(pid)
        current = root.start if root is not None else None
    else:
        from zdd.diagnostics import process_start_time

        current = process_start_time(pid)
    if not expected_start or current != expected_start:
        return [(pid, expected_start, False)]
    tree = [(pid, expected_start), *census.descendants(pid, processes)]
    return [(member, start, _signal_denied(member)) for member, start in tree]


@dataclass(frozen=True)
class HostedRetirement:
    """What retiring a hosted transport's tree signalled or left alone.

    ``starts`` holds the identity each of those pids carried when the census
    enumerated it (the launch-time tokens for the child and Host); custody and
    exit confirmation use exactly these, never a token read later.
    """

    signalled: list[int]
    denied: list[int]
    refused: list[int]
    starts: Mapping[int, str | None] = field(default_factory=dict, compare=False)

    @property
    def held(self) -> list[int]:
        """Every pid that may still run against the session."""
        return self.signalled + self.denied + self.refused


def terminate_hosted_tree(
    child_pid: int | None, child_start: str | None,
    host_pid: int | None, host_start: str | None,
) -> HostedRetirement:
    """Terminate a hosted transport child's tree, then its Host, by identity.

    Each signal is bound to the start-time token recorded when the Host was
    launched, or for a descendant to the token the census read with it.
    Returns the pids signalled, those in the child's tree that run as another
    user (a sudo-wrapped elevated launch; they exit on the stdin EOF their
    Host's death delivers), and those left alone because they are no longer
    the processes the launch started, with every one's census token. The
    child's tree is read from a single census; this blocks, so callers on the
    event loop run it in a worker thread.
    """
    census = _tree_census(child_pid, child_start) if child_pid and not _process_gone(child_pid) else []
    starts: dict[int, str | None] = {pid: start for pid, start, _ in census}
    denied = [pid for pid, _, unsignalable in census if unsignalable]
    targets = [(pid, start) for pid, start, unsignalable in census if not unsignalable]
    if host_pid and not _process_gone(host_pid):
        targets.append((host_pid, host_start))
        starts[host_pid] = host_start
    refused = [pid for pid, expected in targets if terminate_retained(pid, expected) in _IDENTITY_REFUSALS]
    signalled = [pid for pid, _ in targets if pid not in refused]
    return HostedRetirement(signalled, denied, refused, starts)


def retire_hosted_record(rec: Any) -> HostedRetirement:
    """Terminate a hosted transport record's tree and Host, holding survivors.

    Signals are bound to the start tokens the record retained at launch; what
    may still run is held in :mod:`.hosted_cleanup_pending` until it is seen
    to exit. Blocking (``/proc`` census, signals, ledger write): call it off
    the event loop where one is running. The index record itself is left to
    the caller.
    """
    from agent_remote_driver.session_host.osutil import reap_zombie

    extra = getattr(rec, "extra", None) or {}
    retired = terminate_hosted_tree(
        rec.child_pid, extra.get("child_process_start"),
        rec.host_pid, extra.get("host_process_start"),
    )
    denied, refused = retired.denied, retired.refused
    if denied:
        log.warning(
            "Session %s: hosted transport process(es) %s run as another user and "
            "cannot be signalled; stopping their Host closes their stdin so they "
            "exit on EOF", rec.session_id, denied,
        )
    if refused:
        log.warning(
            "Session %s: left pid(s) %s alone; they are no longer the processes "
            "its hosted transport launched", rec.session_id, refused,
        )
    # Clear the zombie a Host we parented leaves behind (no-op for a
    # reattached Host that init reaps, or on Windows).
    for pid in (rec.child_pid, rec.host_pid):
        if pid not in refused:
            reap_zombie(pid)
    if retired.held:
        # Hold what may still run against the session until it is seen to
        # exit, so no relaunch starts a second agent beside it.
        try:
            hosted_cleanup_pending.record(
                rec.session_id, retired.held, retired.starts, elevated=bool(denied),
            )
        except Exception:  # teardown must finish; the gap is logged
            log.warning(
                "Session %s: could not record its hosted transport's pending exit",
                rec.session_id, exc_info=True,
            )
    return retired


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


def _warn_survivors(session_id: str, denied: list[int], reason: str) -> None:
    log.warning(
        "Hosted transport for session %s (%s): process(es) %s run as another "
        "user and could not be signalled; their Host was stopped to close "
        "their stdin, but they had not exited after %.0fs",
        session_id, reason, denied, ELEVATED_EXIT_GRACE_S,
    )


def retire_index_record(index: Any, session_id: str, matches: Callable[[Any], bool]) -> bool | None:
    """Remove a session's Host record only while it is still the matched one.

    The match and the removal happen under the index's cross-process lock, so
    a Host another bridge generation registered for the session meanwhile
    keeps its record. Returns ``None`` when no record exists, ``True`` once
    the matched record is removed, and ``False`` when the slot now holds
    another Host or the index could not be read.
    """
    if index is None:
        return None
    try:
        index.refresh()
        current = index.get(session_id)
        if current is None:
            return None
        if not matches(current):
            return False
        with index.retiring_current(current) as admitted:
            return bool(admitted)
    except Exception:
        log.warning("Could not settle session %s's Host index record", session_id, exc_info=True)
        return False


class HostedLaunchCustody(LocalSpawner):
    """A local Host spawner that keeps custody of what it launched.

    A failed or cancelled start must not orphan the Host and its transport
    child, including a Host whose launch finished after the caller was
    cancelled; :meth:`reap` retires exactly the Host this spawner started.
    """

    def __init__(self, *, index_path: str | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        # The Host index whose live records name the stderr logs pruning keeps.
        self.index_path = index_path
        self.spawned: SpawnedHost | None = None
        self._starts: dict[int, str | None] = {}
        self.reaped: dict[str, Any] | None = None
        # Transport children (ssh clients, provider commands) keep a bounded
        # private stderr log; a local copilot child's stderr stays discarded.
        self.capture_stderr = False
        self.stderr_log: str | None = None

    def stderr_tail(self, lines: int = 10) -> str:
        """The newest lines the transport child wrote to stderr."""
        return _read_stderr_tail(self.stderr_log, lines)

    async def spawn(self, child_argv: list[str], **kwargs: Any) -> SpawnedHost:
        env = settle_unset(dict(kwargs.get("env") or {}))
        if self.capture_stderr:
            # Creating and pruning the log directory is filesystem work; keep
            # it off the event loop like the Host launch itself.
            self.stderr_log = await asyncio.to_thread(
                _new_stderr_log, str(kwargs.get("session_id") or "session"), self.index_path,
            )
            env[CHILD_STDERR_LOG_ENV] = self.stderr_log
        if kwargs.get("cwd"):
            # Every path handed to the Host is absolute: it resolves them
            # from its own working directory, not this frontend's.
            kwargs["cwd"] = os.path.abspath(kwargs["cwd"])
        kwargs["env"] = env
        launch = asyncio.ensure_future(super().spawn(child_argv, **kwargs))
        try:
            spawned = await asyncio.shield(launch)
        except asyncio.CancelledError:
            with contextlib.suppress(BaseException):
                self._retain(await launch)
            raise
        self._retain(spawned)
        return spawned

    def _retain(self, spawned: SpawnedHost) -> None:
        from zdd.diagnostics import process_start_time

        self.spawned = spawned
        for pid in (spawned.child_pid, spawned.host_pid):
            if pid:
                self._starts[pid] = process_start_time(pid)

    def launch_identity(self, spawned: Any) -> dict[str, str | None]:
        """The start tokens retained when ``spawned`` was launched, if ours."""
        if spawned is None or spawned is not self.spawned:
            return {}
        return {
            "host_process_start": self._starts.get(spawned.host_pid),
            "child_process_start": self._starts.get(spawned.child_pid),
        }

    async def reap(self, manager: SessionManager, session_id: str, reason: str) -> dict[str, Any] | None:
        """Terminate the transport child, then its Host, and drop their record."""
        spawned = self.spawned
        if spawned is None:
            return None
        if self.reaped is not None:
            return self.reaped
        from agent_remote_driver.session_host.osutil import reap_zombie

        def retire() -> tuple[bool, list[int], list[int]]:
            # Only the Host and child this custody spawned are candidates, and
            # each signal is bound to the identity recorded at spawn time.
            retired = terminate_hosted_tree(
                spawned.child_pid, self._starts.get(spawned.child_pid),
                spawned.host_pid, self._starts.get(spawned.host_pid),
            )
            denied, refused = retired.denied, retired.refused
            for pid in (spawned.child_pid, spawned.host_pid):
                if pid and pid not in refused:
                    reap_zombie(pid)
            # Whatever may still run stays held against this session, by the
            # identity the census read it with, until it is seen to exit, so
            # no relaunch starts a second agent beside it.
            grace = ELEVATED_EXIT_GRACE_S if denied else _REAP_GRACE_S
            try:
                hosted_cleanup_pending.record(
                    session_id, retired.held, retired.starts, elevated=bool(denied),
                )
            except OSError:
                log.warning("Could not record session %s's pending exit", session_id, exc_info=True)
                return wait_gone(retired.held, grace, retired.starts), denied, refused
            return hosted_cleanup_pending.settled(session_id, grace), denied, refused

        log.info(
            "Reaping hosted transport for session %s (host pid=%s, child pid=%s): %s",
            session_id, spawned.host_pid, spawned.child_pid, reason,
        )
        gone, denied, refused = await asyncio.to_thread(retire)
        if denied and not gone:
            _warn_survivors(session_id, denied, reason)
        if refused:
            log.warning(
                "Hosted transport for session %s (%s): left pid(s) %s alone; they "
                "are no longer the processes this launch started", session_id, reason, refused,
            )
        settled = retire_index_record(
            getattr(manager, "_host_index", None), session_id,
            lambda record: record.host_pid == spawned.host_pid,
        )
        if gone and settled is not False:
            from . import bridge_lock

            with contextlib.suppress(Exception):
                bridge_lock.remove_sync(session_id)
        with contextlib.suppress(Exception):
            await spawned.aclose()
        self.reaped = {
            "pid": spawned.child_pid, "host_pid": spawned.host_pid, "reaped": gone,
            **({} if gone else {"cleanup_pending": True}),
            **({"signal_denied": denied} if denied else {}),
            **({"identity_refused": refused} if refused else {}),
        }
        return self.reaped

    @property
    def cleanup_pending(self) -> bool:
        """Whether a reaped launch left processes not yet seen to exit."""
        return bool(self.reaped and self.reaped.get("cleanup_pending"))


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

