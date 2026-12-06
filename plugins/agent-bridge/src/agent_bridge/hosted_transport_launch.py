"""Session-Host hosting for SSH and command transports.

Every ACP session runs under a Session Host. Local copilot launches and the
CodeSpace/container far-side Hosts have their own spawners; this module covers
the remaining transports -- machine-mesh SSH targets and command targets
(``spawn_command`` providers, sudo-wrapped elevated launches and the elevated
sub-daemon relay). Their pre-launch work (hosting policy, auth hooks, SSH
connectivity, remote worktree binding, plugin staging, elevated re-kick) still
runs here in the bridge, but the resulting transport process -- a
self-contained ``ssh`` client or the provider command -- becomes the child of a
**local** Session Host. A bridge restart, cutover or drain then detaches and
reattaches like any other hosted session instead of closing the transport's
stdio and cancelling its turn.

:class:`HostedLaunch` is the prepared description (argv, env, cwd) a spawner
consumes; a far-side SSH spawner can consume the same description later.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from agent_remote_driver.session_host.child_io import (
    CHILD_ENV_UNSET_ENV, CHILD_STDERR_LOG_ENV, env_key, stderr_tail as _read_stderr_tail,
)

from . import hosted_cleanup_pending
from .session_host.local_spawner import LocalSpawner

if TYPE_CHECKING:
    from .acp_client import AcpClient
    from .connect import ConnectTracker
    from .session_host.spawner import SpawnedHost
    from .session_manager import Session, SessionManager
    from .transport import SpawnTarget

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class HostedLaunch:
    """A prepared transport launch: what a Session Host runs as its child.

    ``env`` is an overlay on the Host's environment (see
    :func:`launch_overlay`). ``boundary`` names the transport for
    launch-timing logs: ``ssh``, ``command`` or ``elevated``.
    """

    argv: list[str]
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    boundary: str = "command"


def far_side_venue(target: SpawnTarget) -> str | None:
    """Name the far-side venue (``container``/``CodeSpace``) ``target`` needs.

    Such a target runs under its venue's own Session Host; its raw stdio
    command must never be hosted locally instead.
    """
    container = target.container
    if isinstance(container, dict) and container.get("name"):
        return "container"
    codespace = target.codespace
    if isinstance(codespace, dict) and codespace.get("name"):
        return "CodeSpace"
    if target.spawn_command:
        from .session_host.codespace_transport import parse_codespace_target

        if parse_codespace_target(target.spawn_command) is not None:
            return "CodeSpace"
    return None


async def prepare_hosted_launch(
    target: SpawnTarget,
    *,
    tracker: ConnectTracker | None = None,
    connect_timeout: float | None = None,
    session_id: str = "",
) -> HostedLaunch:
    """Run an SSH/command target's pre-launch work and describe its child.

    Raises ``RuntimeError`` for a CodeSpace/container target (those run under
    their far-side Host) and for any other target shape rather than guessing a
    transport for it.
    """
    from .hosting_policy import require_target_hosting
    from .transport import prepare_command_launch, prepare_ssh_launch

    if target.type == "remote-acp":
        raise ValueError("Remote ACP endpoints are connections, not hosted launches")
    venue = far_side_venue(target)
    if venue is not None:
        raise RuntimeError(
            f"A {venue} target must run under its far-side "
            "Session Host; refusing to host its transport command locally"
        )
    await require_target_hosting(target)
    # The child's own working directory is remote (ssh) or chosen by its
    # command; the Host only needs a stable local directory to start it in.
    # An ssh client's config checks run in that same directory, so relative
    # paths in its argv or configuration name the files the child will use.
    host_cwd = await asyncio.to_thread(_host_cwd)
    env: Mapping[str, str] | None
    if target.type == "command" or target.spawn_command:
        argv, env = await prepare_command_launch(target)
        boundary = "elevated" if target.elevated else "command"
    elif target.type == "ssh":
        if tracker is None:
            from .connect import ConnectTracker

            tracker = ConnectTracker(session_id=session_id)
        # The hosted client outlives the bridge's SSH connection, so it owns
        # its auth-hook forwards on ports of its own (never the connection's).
        manager, remote_cmd, forwards = await prepare_ssh_launch(
            target, tracker=tracker, connect_timeout=connect_timeout,
            session_id=session_id, own_forwards=True,
        )
        from ssh_manager.self_contained_launch import ProxiedRouteUnsupportedError

        try:
            argv, ssh_env = await manager.direct_stdio_command(
                cast(str, target.host), remote_cmd, port_forwards=forwards, cwd=host_cwd,
            )
        except ValueError as exc:
            from .connect import ConnectError, ConnectStage

            if isinstance(exc, ProxiedRouteUnsupportedError):
                msg = (
                    f"Hosted SSH sessions from a Windows bridge cannot use a proxied route yet: "
                    f"the route to {target.host} needs a ProxyCommand or ProxyJump broker "
                    "that the Session Host does not own"
                )
            else:
                msg = f"refusing to launch a self-contained SSH client for {target.host}: {exc}"
            tracker.failed(ConnectStage.SSH_TO_TARGET, msg, retryable=False)
            raise ConnectError(
                ConnectStage.SSH_TO_TARGET, msg, retryable=False, cause=exc,
            ) from exc
        # ssh-manager's ``None`` inherits the ambient environment; a mapping,
        # even an empty one, is the client's complete environment.
        env, boundary = ssh_env, "ssh"
    else:
        raise RuntimeError(
            f"Target type {target.type!r} has no Session Host transport; "
            "refusing to launch it outside a Session Host"
        )
    return HostedLaunch(argv=list(argv), env=launch_overlay(env), cwd=host_cwd, boundary=boundary)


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


def unset_names(names: Iterable[str], supplied: Iterable[str]) -> list[str]:
    """The ``names`` a child must not inherit because ``supplied`` lacks them.

    Names match by the Host's own rule (case-insensitively on Windows), so an
    ambient ``PATH`` is not listed when the launch supplies ``Path`` -- the
    Host would otherwise unset the supplied value too.
    """
    keys = {env_key(name) for name in supplied}
    return sorted({name for name in names if env_key(name) not in keys})


def _host_cwd() -> str:
    """The Host's absolute start directory, created if needed (blocking I/O)."""
    from .config import config_dir

    host_cwd = os.path.abspath(config_dir())
    os.makedirs(host_cwd, exist_ok=True)
    return host_cwd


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

    The descendants are walked once, and only while ``pid`` is still the
    retained process; otherwise ``pid`` alone is returned, for its signal to
    be refused. Every token and permission is read before any signal, so a
    descendant that exits and whose pid is reused before its turn is refused
    rather than signalled. Blocking ``/proc`` work: run it off the event loop.
    """
    from zdd.diagnostics import process_start_time

    if not expected_start or process_start_time(pid) != expected_start:
        return [(pid, expected_start, False)]
    from agent_remote_driver.session_host.osutil import _posix_descendant_pids

    tree = [(pid, expected_start), *((d, process_start_time(d)) for d in _posix_descendant_pids(pid))]
    return [(member, start, _signal_denied(member)) for member, start in tree]


def terminate_hosted_tree(
    child_pid: int | None, child_start: str | None,
    host_pid: int | None, host_start: str | None,
) -> tuple[list[int], list[int], list[int]]:
    """Terminate a hosted transport child's tree, then its Host, by identity.

    Each signal is bound to the start-time token recorded when the Host was
    launched. Returns ``(signalled, denied, refused)``: the pids signalled,
    those in the child's tree that run as another user (a sudo-wrapped
    elevated launch; they exit on the stdin EOF their Host's death delivers),
    and those left alone because they are no longer the processes the launch
    started. The child's tree is read from a single census; this blocks, so
    callers on the event loop run it in a worker thread.
    """
    census = _tree_census(child_pid, child_start) if child_pid and not _process_gone(child_pid) else []
    denied = [pid for pid, _, unsignalable in census if unsignalable]
    targets = [(pid, start) for pid, start, unsignalable in census if not unsignalable]
    if host_pid and not _process_gone(host_pid):
        targets.append((host_pid, host_start))
    refused = [pid for pid, expected in targets if terminate_retained(pid, expected) in _IDENTITY_REFUSALS]
    signalled = [pid for pid, _ in targets if pid not in refused]
    return signalled, denied, refused


@dataclass(frozen=True)
class HostedRetirement:
    """What retiring a hosted transport's Host record signalled or left alone."""

    signalled: list[int]
    denied: list[int]
    refused: list[int]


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
    starts = {rec.child_pid: extra.get("child_process_start"), rec.host_pid: extra.get("host_process_start")}
    signalled, denied, refused = terminate_hosted_tree(
        rec.child_pid, starts[rec.child_pid], rec.host_pid, starts[rec.host_pid],
    )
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
    held = signalled + denied + refused
    if held:
        # Hold what may still run against the session until it is seen to
        # exit, so no relaunch starts a second agent beside it.
        try:
            hosted_cleanup_pending.record(rec.session_id, held, starts, elevated=bool(denied))
        except Exception:  # teardown must finish; the gap is logged
            log.warning(
                "Session %s: could not record its hosted transport's pending exit",
                rec.session_id, exc_info=True,
            )
    return HostedRetirement(signalled, denied, refused)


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


class HostedLaunchCustody(LocalSpawner):
    """A local Host spawner that keeps custody of what it launched.

    A failed or cancelled start must not orphan the Host and its transport
    child, including a Host whose launch finished after the caller was
    cancelled; :meth:`reap` retires exactly the Host this spawner started.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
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
        env = dict(kwargs.get("env") or {})
        if CHILD_ENV_UNSET_ENV in env:
            # Never unset a name the final launch overlay supplies itself
            # (for example the session id added after preparation).
            env[CHILD_ENV_UNSET_ENV] = json.dumps(unset_names(json.loads(env[CHILD_ENV_UNSET_ENV]), env))
        if self.capture_stderr:
            # Creating and pruning the log directory is filesystem work; keep
            # it off the event loop like the Host launch itself.
            self.stderr_log = await asyncio.to_thread(
                _new_stderr_log, str(kwargs.get("session_id") or "session"),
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
            signalled, denied, refused = terminate_hosted_tree(
                spawned.child_pid, self._starts.get(spawned.child_pid),
                spawned.host_pid, self._starts.get(spawned.host_pid),
            )
            for pid in (spawned.child_pid, spawned.host_pid):
                if pid and pid not in refused:
                    reap_zombie(pid)
            # Whatever may still run stays held against this session until it
            # is seen to exit, so no relaunch starts a second agent beside it.
            grace = ELEVATED_EXIT_GRACE_S if denied else _REAP_GRACE_S
            try:
                hosted_cleanup_pending.record(
                    session_id, signalled + denied + refused, self._starts, elevated=bool(denied),
                )
            except OSError:
                log.warning("Could not record session %s's pending exit", session_id, exc_info=True)
                return wait_gone(signalled + denied + refused, grace, self._starts), denied, refused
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
        index = getattr(manager, "_host_index", None)
        record = index.get(session_id) if index is not None else None
        if index is not None and record is not None and record.host_pid == spawned.host_pid:
            with contextlib.suppress(Exception):
                index.remove(session_id)
        if gone and (record is None or record.host_pid == spawned.host_pid):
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


def child_exit_handler(client: Any, stderr_log: str | None, on_event: Any = None) -> Any:
    """The Host child-exit callback for ``client``, surfacing the stderr tail.

    A hosted transport child writes its stderr to the Host's bounded log, not
    to this frontend; when it exits, log and emit the tail as ``acp_child_log``
    events and fold it into the terminal error, as a bridge-owned child did.
    The Host may report the exit just before its last stderr chunk lands, so
    the tail is best effort.
    """
    if not stderr_log:
        return client.mark_host_child_exited
    surfaced = False

    def exited(exit_code: int) -> None:
        nonlocal surfaced
        tail = _read_stderr_tail(stderr_log)
        if tail and not surfaced:
            surfaced = True
            for line in tail.splitlines():
                log.warning("[child stderr] %s", line)
                if on_event is not None:
                    with contextlib.suppress(Exception):
                        on_event("acp_child_log", {"text": line})
        client.mark_host_child_exited(exit_code)
        if tail:
            # Append to the terminal error the exit just latched, as
            # AcpClient.stderr_tail does for a client-owned child.
            client._connection_loss_error = f"{client._connection_loss_error}\n{tail}"

    return exited


def spawner_stderr_tail(spawner: Any) -> str:
    """The stderr tail a hosted-launch spawner captured ("" for any other)."""
    tail = getattr(spawner, "stderr_tail", None)
    value = tail() if isinstance(spawner, HostedLaunchCustody) and callable(tail) else ""
    return value if isinstance(value, str) else ""


_STDERR_LOG_RETENTION_SECONDS = 7 * 24 * 3600


def _new_stderr_log(session_id: str) -> str:
    """A private, uniquely named stderr log for one hosted transport child.

    The Host bounds each log's size; launches prune logs older than a week so
    a detached session's diagnostics outlive a bridge restart without
    accumulating forever.
    """
    import secrets
    from pathlib import Path

    from .config import config_dir

    # The Host starts in its own directory, so a relative config root (for
    # example AGENT_BRIDGE_CONFIG_DIR=state) must be anchored here first.
    directory = Path(os.path.abspath(config_dir())) / "hosted-stderr"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    cutoff = time.time() - _STDERR_LOG_RETENTION_SECONDS
    for old in directory.glob("*.log"):
        with contextlib.suppress(OSError):
            if old.stat().st_mtime < cutoff:
                old.unlink()
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in session_id)[:64]
    return str(directory / f"{safe}-{secrets.token_hex(4)}.log")


def _default_cwd(target: SpawnTarget) -> str:
    from .session_manager import _default_cwd as default

    return default(target)


def _venue_workspace_cwd(target: SpawnTarget) -> str | None:
    from .session_manager import _venue_workspace_cwd as venue

    return venue(target)


class _HostedTransportMixin:
    """Connect a session's ACP client through a Session Host for any target."""

    async def _retire_replaced_host(self, rec: Any, reason: str) -> None:
        """Retire the Host a relaunch replaces, never losing far-side custody.

        A local record is reaped directly, and the relaunch is refused while a
        reaped hosted transport has not been seen to exit. A far-side
        (CodeSpace/container) Host is killed by the awaited, verified remote
        reap; when that is
        inconclusive its record, forward and venue claim stay in place and the
        relaunch is refused rather than starting a second agent beside it.
        """
        manager = cast("SessionManager", self)
        if getattr(rec, "boundary", "local") == "local":
            if not await self._reap_local_host(None, rec, reason):
                raise hosted_cleanup_pending.HostedCleanupPendingError()
            return
        from .session_manager import RemoteHostRecoveryPendingError

        endpoint = getattr(rec, "endpoint", None) or {}
        log.info(
            "Retiring %s Session Host for session %s (far pid=%s): %s",
            rec.boundary, rec.session_id, rec.host_pid, reason,
        )
        if not endpoint or not await manager._remote_reap(rec, endpoint):
            raise RemoteHostRecoveryPendingError(
                f"Could not verify that the previous {rec.boundary} Session Host "
                f"for {rec.session_id} exited; retained its record rather than "
                "launching a duplicate agent"
            )
        manager._kill_forward_sync(rec.session_id, release_container_lock=False)
        index = manager._host_index
        current = index.get(rec.session_id) if index is not None else None
        if current is not None and (current.boundary, current.host_pid) == (rec.boundary, rec.host_pid):
            index.remove(rec.session_id)
        from . import bridge_lock

        with contextlib.suppress(Exception):
            bridge_lock.remove_sync(rec.session_id)
        manager._disconnected_reattach_failures.pop(rec.session_id, None)

    async def _reap_local_host(self, session: Any, rec: Any, reason: str) -> bool:
        """Reap a local Host record, verifying a hosted transport child exits.

        Other local records keep the plain reap. A hosted transport's child
        tree and Host are signalled only while they still carry the identity
        recorded at launch, from one census taken off the event loop (see
        :meth:`_reap_host_record_async`); the child -- and
        any part of its tree that runs as another user (a sudo-wrapped
        elevated launch), which the reap cannot signal and which exits on the
        stdin EOF its Host's death delivers -- is awaited for a bounded grace,
        and the outcome is logged and recorded as a ``hosted_transport_reaped``
        event rather than assumed. Returns whether the reaped processes were
        seen to exit; until they are, :mod:`.hosted_cleanup_pending` refuses a
        relaunch of the session.
        """
        manager = cast("SessionManager", self)
        retired = await manager._reap_host_record_async(rec, reason)
        if retired is None:
            return True
        denied, refused = retired.denied, retired.refused
        # The reap held what may still run against the session; wait out the
        # grace for it to be seen to exit (by launch identity, so a reused
        # pid does not count as a survivor).
        exited = await asyncio.to_thread(
            hosted_cleanup_pending.settled, rec.session_id,
            ELEVATED_EXIT_GRACE_S if denied else _REAP_GRACE_S,
        )
        if denied and not exited:
            _warn_survivors(rec.session_id, denied, reason)
        elif not exited:
            log.warning(
                "Hosted transport child pid=%s for session %s had not exited %.0fs "
                "after its reap (%s)", rec.child_pid, rec.session_id, _REAP_GRACE_S, reason,
            )
        if getattr(session, "event_log", None) is not None:
            session.event_log.append("hosted_transport_reaped", {
                "reason": reason, "pid": rec.child_pid, "exited": exited,
                **({"signal_denied": denied} if denied else {}),
                **({"identity_refused": refused} if refused else {}),
            })
        return exited

    def _hosted_launch_custody(self) -> HostedLaunchCustody:
        manager = cast("SessionManager", self)
        return HostedLaunchCustody(
            unexpected_reap_seconds=manager._session_host_unexpected_reap_seconds,
            active_reap_seconds=manager._session_host_active_reap_seconds,
            ready_timeout=manager._timeouts.session_host_ready,
        )

    async def _connect_owned_host(
        self,
        session: Session,
        *,
        on_acp_event: Any,
        permission_callback: Any | None,
        tracker: ConnectTracker | None = None,
        connect_timeout: float | None = None,
        load_session_id: str | None = None,
        target: SpawnTarget | None = None,
        suppress_replay: bool = True,
        keep_auto_approve: bool = False,
        session_cwd: str | None = None,
        custody: HostedLaunchCustody | None = None,
        model: str | None = None,
        effort: str | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
    ) -> tuple[AcpClient, str]:
        """Launch ``session``'s agent under a Session Host and open its ACP session.

        Local targets use the local copilot launch; SSH and command targets
        host their prepared transport process (:func:`prepare_hosted_launch`).
        A failure or cancellation reaps whatever Host this call started.
        """
        from .connect import ConnectTracker
        from .owned_workspace import prepare_session as prepare_owned_workspace

        manager = cast("SessionManager", self)
        # Never start a second agent beside a previous launch whose processes
        # have not been seen to exit (a value-free, retry-later refusal).
        await asyncio.to_thread(hosted_cleanup_pending.require_settled, session.session_id)
        await prepare_owned_workspace(session, manager._db)
        target = target if target is not None else session.target
        tracker = tracker if tracker is not None else ConnectTracker(session_id=session.session_id)
        common: dict[str, Any] = {
            "tracker": tracker, "session_id": session.session_id,
            "on_acp_event": on_acp_event, "permission_callback": permission_callback,
            "mcp_servers": mcp_servers if mcp_servers is not None else session.mcp_servers,
            "load_session_id": load_session_id,
            "model": model if model is not None else session.model_override,
            "effort": effort if effort is not None else session.effort_override,
            "suppress_replay": suppress_replay, "keep_auto_approve": keep_auto_approve,
        }
        custody = custody if custody is not None else self._hosted_launch_custody()
        try:
            if target.type == "local":
                return await manager._connect_via_session_host(
                    target, spawner=custody, session_cwd=session_cwd, **common,
                )
            hosted = await prepare_hosted_launch(
                target, tracker=tracker, connect_timeout=connect_timeout,
                session_id=session.session_id,
            )
            custody.capture_stderr = True
            return await manager._connect_via_session_host(
                target, spawner=custody, hosted_launch=hosted,
                privileged_session=session,
                session_cwd=(
                    session_cwd or _venue_workspace_cwd(target) or target.cwd
                    or _default_cwd(target)
                ),
                **common,
            )
        except BaseException:
            with contextlib.suppress(Exception):
                await custody.reap(manager, session.session_id, "hosted launch failed")
            raise
