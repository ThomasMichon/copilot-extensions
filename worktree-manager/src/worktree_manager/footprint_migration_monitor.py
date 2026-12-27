"""Retire a Worktrees status monitor that holds state a footprint migration moves.

The monitor has no stop verb. It retires itself when its control surface
receives the ``shutdown`` action, authenticated by the token in its runtime
root. Only a monitor whose routing record names the holder's exact process
identity is asked to shut down. One that does not exit within the grace, or
that no record names, is terminated through an OS handle bound to that
identity, never by PID alone. Without a process identity (the macOS census
records none) nothing is signalled, and the drain waits for the operator.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

from . import footprint_migration_processes as processes
from .footprint_migration_processes import ProcessInfo

ROUTING_DIR = "status-monitor-routing"
TOKEN_FILE = "status-monitor-control.token"
# Longer than the monitor's own bounded drain of accepted work after a shutdown.
GRACE_S = 150.0
_REQUEST_TIMEOUT_S = 5.0
_MAX_RESPONSE = 65536
_POLL_S = 0.25
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}

Identity = Callable[[int], str | None]
Terminate = Callable[..., dict[str, Any]]
Request = Callable[[str, int, str], dict[str, Any]]


def _identity(pid: int) -> str | None:
    from zdd.diagnostics import process_start_time

    return process_start_time(pid)


def _terminate(pid: int, token: str, *, exit_timeout: float) -> dict[str, Any]:
    from zdd.diagnostics import terminate_pid_if_identity

    return terminate_pid_if_identity(pid, token, exit_timeout=exit_timeout)


def request_shutdown(host: str, port: int, token: str) -> dict[str, Any]:
    """Send the control surface's ``shutdown`` action; the monitor's result."""
    envelope = {"version": 1, "token": token, "action": "shutdown", "payload": {}}
    body = json.dumps(envelope, separators=(",", ":")).encode("utf-8") + b"\n"
    with socket.create_connection((host, port), timeout=_REQUEST_TIMEOUT_S) as sock:
        sock.settimeout(_REQUEST_TIMEOUT_S)
        sock.sendall(body)
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = sock.recv(_MAX_RESPONSE)
            if not chunk:
                break
            size += len(chunk)
            if size > _MAX_RESPONSE:
                raise ValueError("status-monitor shutdown response exceeds its bound")
            chunks.append(chunk)
            if chunk.endswith(b"\n"):
                break
    response = json.loads(b"".join(chunks).decode("utf-8"))
    result = response.get("result") if isinstance(response, dict) else None
    if not isinstance(result, dict):
        raise ValueError("status-monitor control response missing result")
    return result


def _endpoint(roots: Iterable[Path], pid: int, token: str) -> tuple[str, int, Path] | None:
    """The loopback control endpoint a runtime root records for exactly this process."""
    from zdd import routing

    for root in roots:
        table = routing.read_table(root / ROUTING_DIR)
        if not table:
            continue
        for key in ("active", "previous"):
            raw = table.get(key)
            endpoint = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
            if (
                endpoint is not None and endpoint.pid == pid
                and endpoint.process_start_time == token and endpoint.client_host in _LOOPBACK
            ):
                return endpoint.client_host, endpoint.port, root
    return None


def _exited(process: ProcessInfo, deadline: float) -> bool:
    while True:
        if processes.start_ticks(process.pid) != process.started:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_S)


def _retire_one(
    roots: Sequence[Path], process: ProcessInfo, grace: float, *,
    identity: Identity, terminate: Terminate, request: Request,
) -> dict[str, Any]:
    record: dict[str, Any] = {"pid": process.pid}
    if process.started is None:
        return {**record, "method": "identity-unavailable", "exited": False}
    if sys.platform == "darwin":
        # A census birth token qualifies observation, not native monitor retirement.
        return {**record, "method": "native-retirement-unqualified", "exited": False}
    token = identity(process.pid)
    if processes.start_ticks(process.pid) != process.started:
        return {**record, "method": "already-exited", "exited": True}
    if not token:
        return {**record, "method": "identity-unavailable", "exited": False}
    if token != str(process.started):
        # The PID now names another process than the holder the census saw.
        return {**record, "method": "identity-mismatch", "exited": False}
    found = _endpoint(roots, process.pid, token)
    if found is not None:
        host, port, root = found
        try:
            secret = (root / TOKEN_FILE).read_text(encoding="utf-8").strip()
            accepted = bool(secret) and request(host, port, secret).get("shutdown") is True
        except (OSError, ValueError) as error:
            record["shutdownError"] = f"{type(error).__name__}: {error}"
            accepted = False
        if accepted and _exited(process, time.monotonic() + grace):
            return {**record, "method": "shutdown", "exited": True}
        record["shutdownAccepted"] = accepted
    outcome = terminate(process.pid, token, exit_timeout=_REQUEST_TIMEOUT_S)
    exited = bool(outcome.get("exit_confirmed")) or _exited(
        process, time.monotonic() + _REQUEST_TIMEOUT_S,
    )
    return {**record, "method": "terminated", "exited": exited,
            "identityVerified": bool(outcome.get("identity_verified"))}


def retire(
    roots: Sequence[Path], holders: Iterable[ProcessInfo], grace: float = GRACE_S, *,
    identity: Identity = _identity, terminate: Terminate = _terminate,
    request: Request = request_shutdown,
) -> list[dict[str, Any]]:
    """Retire each status-monitor holder; one record per holder.

    ``exited`` is false when the monitor still runs: with ``identity-unavailable``
    nothing was signalled and the drain waits for it.
    """
    return [
        _retire_one(roots, process, grace, identity=identity, terminate=terminate,
                    request=request)
        for process in holders
    ]


POST_UPDATE_MONITOR_GRACE_S = 15.0
_MONITOR_READY_TIMEOUT_S = 10.0


def _request_action(host: str, port: int, token: str, action: str) -> dict[str, Any]:
    """Send one authenticated control-surface action and return its ``result`` dict."""
    envelope = {"version": 1, "token": token, "action": action, "payload": {}}
    body = json.dumps(envelope, separators=(",", ":")).encode("utf-8") + b"\n"
    with socket.create_connection((host, port), timeout=_REQUEST_TIMEOUT_S) as sock:
        sock.settimeout(_REQUEST_TIMEOUT_S)
        sock.sendall(body)
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = sock.recv(_MAX_RESPONSE)
            if not chunk:
                break
            size += len(chunk)
            if size > _MAX_RESPONSE:
                raise ValueError(f"status-monitor {action} response exceeds its bound")
            chunks.append(chunk)
            if chunk.endswith(b"\n"):
                break
    response = json.loads(b"".join(chunks).decode("utf-8"))
    result = response.get("result") if isinstance(response, dict) else None
    if not isinstance(result, dict):
        raise ValueError(f"status-monitor {action} response missing result")
    return result


def _health_serving_ready(result: dict[str, Any]) -> bool:
    """Match ``status_monitor_recovery_contract.serving_ready()``."""
    roster, repositories = result.get("worktrees"), result.get("repositories")
    return (
        result.get("status") == "ready"
        and result.get("published") is True
        and isinstance(roster, dict) and roster.get("status") == "ready"
        and isinstance(repositories, dict) and repositories.get("admitting") is True
    )


def _probe_monitor_ready(root: Path, *, request_health: Request | None = None) -> bool:
    """Return True when ``root`` publishes a loopback routing endpoint answering serving-ready ``health``."""
    from zdd import routing

    try:
        endpoint = routing.read_active_endpoint(root / ROUTING_DIR)
        if endpoint is None or endpoint.client_host not in _LOOPBACK:
            return False
        token = (root / TOKEN_FILE).read_text(encoding="utf-8").strip()
        if not token:
            return False
        result = (
            request_health(endpoint.client_host, endpoint.port, token)
            if request_health is not None
            else _request_action(endpoint.client_host, endpoint.port, token, "health")
        )
    except (OSError, ValueError):
        return False
    return isinstance(result, dict) and _health_serving_ready(result)


def _wait_for_monitor_ready(
    root: Path,
    *,
    timeout: float = _MONITOR_READY_TIMEOUT_S,
    probe: Callable[[Path], bool] = _probe_monitor_ready,
    poll: float = _POLL_S,
) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if probe(root):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(poll, max(0.0, deadline - time.monotonic())))


def _new_footprint_active_and_unmigrating(home: Path) -> bool:
    """Return True only when ``new`` is selected and no migration maintenance/fence is active."""
    from . import application_footprints, footprint_migration_state as states

    suite = states.suite_root(home)
    if os.path.lexists(suite / "maintenance"):
        return False
    if os.path.lexists(suite / "footprint-migration" / "fence"):
        return False
    return application_footprints.install_footprint(home) == "new"


def _ensure_selected_new_monitor(
    home: Path,
    *,
    ready_timeout: float = _MONITOR_READY_TIMEOUT_S,
    probe: Callable[[Path], bool] = _probe_monitor_ready,
    run_restart: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
) -> bool:
    """Ensure the selected ``new``-footprint monitor is running and answers authenticated ``health``."""
    from . import footprint_migration_services as services, footprint_migration_state as states

    new_aw = states.suite_root(home) / "apps" / "agent-worktrees"
    if probe(new_aw):
        return True
    launcher, pin_root = services.side_launcher(home, "agent-worktrees", "new")
    if launcher is None or not launcher.is_file():
        return False
    env = services.side_environment(
        services.scrubbed_environment(), home, "agent-worktrees", "new", pin_root=pin_root,
    )
    try:
        proc = run_restart(
            services.launcher_argv(launcher, ["status-monitor-restart"]),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            return False
    except (OSError, subprocess.SubprocessError):
        return False
    return _wait_for_monitor_ready(new_aw, timeout=ready_timeout, probe=probe)


def reconcile_post_update_legacy_daemons(
    home: Path,
    *,
    enumerator: processes.Enumerator = processes.enumerate_processes,
    retire_fn: Callable[..., list[dict[str, Any]]] = retire,
    grace: float = POST_UPDATE_MONITOR_GRACE_S,
    is_new_selected: Callable[[Path], bool] = _new_footprint_active_and_unmigrating,
    ensure_new_monitor: Callable[[Path], bool] = _ensure_selected_new_monitor,
) -> dict[str, Any]:
    """Retire session-less legacy status-monitor holders and surface legacy bridge daemons.

    Runs only on ``install-footprint=new`` hosts after an ordinary update:
    - Excludes symlinked/junctioned legacy roots via ``footprint_migration_copy.classify()``
      so an alias pointing at the new application root can never select the active monitor.
    - Requires routing/PID-record state-root attribution (``state_writers``), never bare
      interpreter/command-line matches, so a legacy interpreter serving another ``AGENT_HOME``
      root is never terminated.
    - Coordinates with footprint switching by revalidating ``is_new_selected(home)`` before
      census, before every retirement call, and before ensuring the replacement monitor.
    - Ensures the selected ``new``-footprint monitor after retiring a legacy monitor so a
      no-op update never leaves active sessions without a status producer.
    - Never force-stops co-running legacy ``~/.agent-bridge`` daemons (surfaces PIDs only).
    """
    from . import (
        footprint_migration_copy as copying,
        footprint_migration_services as services,
    )

    empty: dict[str, Any] = {
        "retired_monitors": [],
        "remaining_monitors": [],
        "legacy_bridge_pids": [],
        "replacement_monitor_ensured": False,
        "replacement_monitor_failed": False,
    }
    if not is_new_selected(home):
        return empty

    legacy_aw = home / ".agent-worktrees"
    legacy_bridge = home / ".agent-bridge"
    aw_ordinary = copying.classify(legacy_aw) == "directory"
    br_ordinary = copying.classify(legacy_bridge) == "directory"
    existing_roots = [
        root
        for root, ok in ((legacy_aw, aw_ordinary), (legacy_bridge, br_ordinary))
        if ok
    ]
    if not existing_roots:
        return empty

    aw_writer = services.state_writers([legacy_aw]) if aw_ordinary else (lambda _p: False)
    br_writer = services.state_writers([legacy_bridge]) if br_ordinary else (lambda _p: False)

    census = processes.census(
        existing_roots,
        writers=services.state_writers(existing_roots),
        enumerator=enumerator,
    )
    legacy_monitors = [
        proc for proc in census.holders
        if aw_ordinary and services._status_monitor(proc) and aw_writer(proc)
    ]
    legacy_bridges = [
        proc for proc in census.holders
        if br_ordinary and services._bridge_daemon(proc) and br_writer(proc)
    ]
    retired: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []
    replacement_ensured = False
    replacement_failed = False
    if legacy_monitors and is_new_selected(home):
        # Ensure the selected new-footprint monitor BEFORE retiring legacy monitors
        # so a failed replacement never drops status production and retries on the next update.
        replacement_ensured = bool(ensure_new_monitor(home))
        if not replacement_ensured:
            replacement_failed = True
        else:
            for proc in legacy_monitors:
                # Revalidate selector/migration state immediately before every destructive call.
                if not is_new_selected(home):
                    break
                for outcome in retire_fn([legacy_aw], [proc], grace=grace):
                    if outcome.get("exited"):
                        retired.append(outcome)
                    else:
                        remaining.append(outcome)
    return {
        "retired_monitors": retired,
        "remaining_monitors": remaining,
        "legacy_bridge_pids": sorted({proc.pid for proc in legacy_bridges}),
        "replacement_monitor_ensured": replacement_ensured,
        "replacement_monitor_failed": replacement_failed,
    }
