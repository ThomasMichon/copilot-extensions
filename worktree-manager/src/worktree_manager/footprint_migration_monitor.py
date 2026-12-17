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
import socket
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


def reconcile_post_update_legacy_daemons(
    home: Path,
    *,
    enumerator: processes.Enumerator = processes.enumerate_processes,
    retire_fn: Callable[..., list[dict[str, Any]]] = retire,
    grace: float = POST_UPDATE_MONITOR_GRACE_S,
) -> dict[str, Any]:
    """Retire session-less legacy status-monitor holders and surface legacy bridge daemons.

    Runs only on ``install-footprint=new`` hosts after an ordinary update:
    - Any co-running legacy ``~/.agent-worktrees`` ``status-monitor`` hosts no
      interactive sessions and is retired cleanly via :func:`retire` so it stops
      competing with the new-footprint monitor and releases legacy venv locks.
    - Any co-running legacy ``~/.agent-bridge`` daemon is **never** force-killed
      automatically (it may host live sessions); its PIDs are returned for
      operator-visible advisory reporting.
    """
    from . import footprint_migration_services as services

    legacy_aw = home / ".agent-worktrees"
    legacy_bridge = home / ".agent-bridge"
    existing_roots = [root for root in (legacy_aw, legacy_bridge) if root.is_dir()]
    if not existing_roots:
        return {"retired_monitors": [], "remaining_monitors": [], "legacy_bridge_pids": []}

    aw_pat = [processes._root_pattern(legacy_aw)]
    br_pat = [processes._root_pattern(legacy_bridge)]
    aw_writer = services.state_writers([legacy_aw]) if legacy_aw.is_dir() else (lambda _p: False)
    br_writer = services.state_writers([legacy_bridge]) if legacy_bridge.is_dir() else (lambda _p: False)

    census = processes.census(
        existing_roots,
        writers=services.state_writers(existing_roots),
        enumerator=enumerator,
    )
    legacy_monitors = [
        proc for proc in census.holders
        if legacy_aw.is_dir()
        and services._status_monitor(proc)
        and (
            processes._under(proc.exe, aw_pat)
            or processes._under(proc.cmdline, aw_pat)
            or aw_writer(proc)
        )
    ]
    legacy_bridges = [
        proc for proc in census.holders
        if legacy_bridge.is_dir()
        and services._bridge_daemon(proc)
        and (
            processes._under(proc.exe, br_pat)
            or processes._under(proc.cmdline, br_pat)
            or br_writer(proc)
        )
    ]
    retired: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []
    if legacy_monitors:
        for outcome in retire_fn([legacy_aw], legacy_monitors, grace=grace):
            if outcome.get("exited"):
                retired.append(outcome)
            else:
                remaining.append(outcome)
    return {
        "retired_monitors": retired,
        "remaining_monitors": remaining,
        "legacy_bridge_pids": sorted({proc.pid for proc in legacy_bridges}),
    }
