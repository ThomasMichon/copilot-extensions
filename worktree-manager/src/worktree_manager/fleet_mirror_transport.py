"""Bounded, cancellation-owned transport for the resident ``fleet-mirror-feed``."""

from __future__ import annotations

import json
import select
import socket
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .worktree_feed_contract import FeedUnavailable
from .worktree_reporting_contract import RECEIVER_FIELD, parse_reporting_context

_MAX_HEALTH_BYTES = 80 * 1024
_MAX_MIRROR_CONTROL_FRAME_BYTES = 256 * 1024
_MAX_MIRROR_FRAME_BYTES = 16 * 1024 * 1024
_MIRROR_IDLE_TIMEOUT_S = 10.0
_ENV_NAME_BY_LABEL: dict[str, str] = {"Win": "windows", "WSL": "wsl", "Linux": "linux"}


def _request(token: str, action: str, payload: dict[str, Any]) -> bytes:
    return (
        json.dumps(
            {"version": 1, "token": token, "action": action, "payload": payload},
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )


def _health_line(
    sock: socket.socket,
    *,
    alive: Callable[[], bool],
    deadline: float,
    max_bytes: int = _MAX_HEALTH_BYTES,
) -> bytes | None:
    pending = bytearray()
    while alive():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("resident health response timed out")
        readable, _, _ = select.select([sock], [], [], min(remaining, 0.1))
        if not readable:
            continue
        chunk = sock.recv(8192)
        if not chunk:
            raise FeedUnavailable("resident authentication/health response is missing", retry=False)
        pending.extend(chunk)
        if len(pending) > max_bytes:
            raise FeedUnavailable("resident health response exceeds its bound", retry=False)
        if b"\n" in pending:
            return bytes(pending)
    return None


def origin_env_id_for_source(source: Any, *, machine_ssh_kind: str) -> str | None:
    """Map a remote machine-SSH Picker source to its canonical ``<machine>:<env>`` mirror key.

    PowerShell SSH sources request ``--include-other-platforms`` (so a Windows
    source also surfaces that machine's WSL worktrees), which the current mirror
    subscription does not carry; return ``None`` for those all-platform sources
    so they retain direct SSH without hiding WSL worktrees.
    """
    if getattr(source, "local", False) or getattr(source, "source_kind", "") != machine_ssh_kind:
        return None
    if str(getattr(source, "shell", "") or "").strip().lower() == "pwsh":
        return None
    env_name = _ENV_NAME_BY_LABEL.get(str(getattr(source, "env", "")))
    machine = str(getattr(source, "machine", "") or "").strip().lower()
    if not env_name or not machine:
        return None
    return f"{machine}:{env_name}"


def fleet_mirror_frames(
    root: Path,
    project: str,
    *,
    origin_env_id: str,
    alive: Callable[[], bool],
    startup_timeout: float,
) -> Iterator[dict[str, Any]]:
    """Stream mirrored remote peer state from the local resident ``fleet-mirror-feed``."""
    from zdd import routing

    startup_deadline = time.monotonic() + startup_timeout
    endpoint = routing.read_active_endpoint(root / "status-monitor-routing")
    if endpoint is None:
        raise FeedUnavailable("resident fleet-mirror endpoint is unavailable")
    if endpoint.client_host not in {"127.0.0.1", "::1"}:
        raise FeedUnavailable("local resident route is not loopback", retry=False)
    token = (root / "status-monitor-control.token").read_text(encoding="utf-8").strip()
    if not token:
        raise FeedUnavailable("resident owner token is unavailable", retry=False)
    try:
        with socket.create_connection(
            (endpoint.client_host, endpoint.port), timeout=min(startup_timeout, 0.25),
        ) as health:
            health.sendall(_request(token, "health", {}))
            health_raw = _health_line(health, alive=alive, deadline=startup_deadline)
        if health_raw is None:
            return
        response = json.loads(health_raw)
        state = response.get("result") if isinstance(response, dict) else None
        if (
            not isinstance(state, dict)
            or not isinstance(state.get("capabilities"), list)
            or "fleet-mirror-v1" not in state["capabilities"]
        ):
            raise FeedUnavailable("resident lacks fleet-mirror-v1", retry=False, connected=False)
        if state.get("status") == "draining":
            raise FeedUnavailable("resident is draining", connected=True)
        payload: dict[str, Any] = {
            "contract_version": 1,
            "project": project,
            "origin_env_id": origin_env_id,
        }
        with socket.create_connection(
            (endpoint.client_host, endpoint.port), timeout=min(startup_timeout, 0.25),
        ) as sock:
            sock.sendall(_request(token, "fleet-mirror-feed", payload))
            buf = bytearray()
            deadline = startup_deadline
            while alive():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise FeedUnavailable(
                        "resident fleet-mirror feed missed its startup/heartbeat deadline",
                        connected=True,
                    )
                readable, _, _ = select.select([sock], [], [], min(remaining, 0.1))
                if not readable:
                    continue
                chunk = sock.recv(65536)
                if not chunk:
                    raise FeedUnavailable("resident fleet-mirror feed disconnected without going-away")
                buf.extend(chunk)
                while b"\n" in buf:
                    line, _, rest = buf.partition(b"\n")
                    buf = bytearray(rest)
                    if len(line) > _MAX_MIRROR_FRAME_BYTES:
                        raise ValueError("resident fleet-mirror feed exceeded its frame bound")
                    frame = json.loads(line)
                    if not isinstance(frame, dict):
                        raise ValueError("resident fleet-mirror feed emitted a non-object frame")
                    kind = frame.get("type")
                    if kind != "snapshot" and len(line) > _MAX_MIRROR_CONTROL_FRAME_BYTES:
                        raise ValueError("resident fleet-mirror non-snapshot feed frame exceeded its frame bound")
                    if kind in {"snapshot", "heartbeat"}:
                        deadline = time.monotonic() + _MIRROR_IDLE_TIMEOUT_S
                    yield frame
                    if not alive() or kind in {"going-away", "error"}:
                        return
                if len(buf) > _MAX_MIRROR_FRAME_BYTES:
                    raise ValueError("resident fleet-mirror feed exceeded its frame bound")
    except (ConnectionRefusedError, ConnectionResetError, BrokenPipeError) as error:
        raise FeedUnavailable(f"resident fleet-mirror feed disconnected: {error}") from error
    except TimeoutError as error:
        raise FeedUnavailable("resident fleet-mirror response timed out", retry=False) from error


def probe_mirror_peer(
    root: Path,
    project: str,
    *,
    origin_env_id: str,
    timeout: float = 0.5,
) -> dict[str, Any] | None:
    """Fast loopback point read checking whether the local mirror carries ``origin_env_id``.

    Returns the peer metadata dictionary when present (and capable of serving
    identity-equivalent rows), or ``None`` when unsubscribed, unsupported, or
    unreachable. Never raises.
    """
    from zdd import routing

    try:
        deadline = time.monotonic() + max(0.05, float(timeout))
        endpoint = routing.read_active_endpoint(root / "status-monitor-routing")
        if endpoint is None or endpoint.client_host not in {"127.0.0.1", "::1"}:
            return None
        token = (root / "status-monitor-control.token").read_text(encoding="utf-8").strip()
        if not token:
            return None
        with socket.create_connection(
            (endpoint.client_host, endpoint.port), timeout=min(timeout, 0.25),
        ) as health:
            health.sendall(_request(token, "health", {}))
            health_raw = _health_line(health, alive=lambda: True, deadline=deadline)
        if health_raw is None:
            return None
        health_resp = json.loads(health_raw)
        state = health_resp.get("result") if isinstance(health_resp, dict) else None
        if (
            not isinstance(state, dict)
            or not isinstance(state.get("capabilities"), list)
            or "fleet-mirror-v1" not in state["capabilities"]
        ):
            return None
        payload: dict[str, Any] = {
            "contract_version": 1,
            "project": project,
            "origin_env_id": origin_env_id,
        }
        with socket.create_connection(
            (endpoint.client_host, endpoint.port), timeout=min(timeout, 0.25),
        ) as sock:
            sock.sendall(_request(token, "fleet-mirror-read", payload))
            raw = _health_line(
                sock, alive=lambda: True, deadline=deadline, max_bytes=_MAX_MIRROR_FRAME_BYTES
            )
        if raw is None:
            return None
        decoded = json.loads(raw)
        result = decoded.get("result") if isinstance(decoded, dict) else None
        if not isinstance(result, dict) or result.get("ok") is not True:
            return None
        peers = result.get("peers")
        if not isinstance(peers, list) or not peers or not isinstance(peers[0], dict):
            return None
        peer: dict[str, Any] = peers[0]
        worktrees = result.get("worktrees")
        has_rows = isinstance(worktrees, list) and len(worktrees) > 0
        reporter = parse_reporting_context(peer) or parse_reporting_context(result)
        if has_rows and reporter is None:
            return None
        return peer
    except Exception:
        return None


def consume_peer_feed(
    root: Path,
    project: str,
    *,
    origin_env_id: str,
    alive: Callable[[], bool],
    startup_timeout: float,
    on_snapshot: Callable[[list[dict[str, Any]], dict[str, Any]], None],
) -> str | None:
    """Consume a remote peer's mirrored rows; return ``None`` if the peer is unsubscribed."""
    stream = fleet_mirror_frames(
        root,
        project,
        origin_env_id=origin_env_id,
        alive=alive,
        startup_timeout=startup_timeout,
    )
    committed = False
    try:
        for frame in stream:
            if not alive():
                return "cancelled"
            kind = frame.get("type")
            if kind == "snapshot":
                peers = frame.get("peers")
                if not isinstance(peers, list) or not peers:
                    return "fleet-mirror peer removed" if committed else None
                peer = peers[0] if isinstance(peers[0], dict) else {}
                raw_rows = [
                    entry["wt"]
                    for entry in (frame.get("worktrees") or [])
                    if isinstance(entry, dict) and isinstance(entry.get("wt"), dict)
                ]
                reporter = parse_reporting_context(peer) or parse_reporting_context(frame)
                if raw_rows and reporter is None:
                    # Without reporter metadata, bare wire rows would lose renamed-host
                    # or unavailable-reporter identity semantics; retain direct SSH.
                    return "fleet-mirror lacks reporting_context" if committed else None
                conn_state = str(peer.get("conn_state", "") or "").strip().lower()
                if conn_state == "live":
                    availability: dict[str, Any] = {"status": "current"}
                else:
                    reason = str(peer.get("last_error") or f"Peer mirror {conn_state or 'unavailable'}")
                    availability = {"status": "stale", "reason": reason}
                rows: list[dict[str, Any]] = [
                    {
                        **{k: v for k, v in row.items() if k != RECEIVER_FIELD},
                        **({RECEIVER_FIELD: dict(reporter)} if reporter is not None else {}),
                    }
                    for row in raw_rows
                ]
                on_snapshot(rows, availability)
                committed = True
            elif kind == "going-away":
                return f"resident fleet-mirror going away: {frame.get('reason') or 'closing'}"
            elif kind == "error":
                if not committed:
                    return None
                err = frame.get("error")
                detail = err.get("message") if isinstance(err, dict) else None
                raise FeedUnavailable(str(detail or "resident fleet-mirror error"), connected=True)
        return "cancelled" if committed else None
    finally:
        close_fn = getattr(stream, "close", None)
        if callable(close_fn):
            close_fn()
