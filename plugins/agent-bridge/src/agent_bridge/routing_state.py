"""Agent-bridge routing-table helpers that preserve forwarded venue routes."""

from __future__ import annotations

import logging
import socket
from pathlib import Path
from typing import Any


class ForwardedRouteRefused(RuntimeError):
    """Raised when local daemon publication would overwrite a venue forward."""


def active_route(config_dir: str | Path) -> dict[str, Any] | None:
    """The raw ``active`` entry of ``active.json``, or ``None``."""
    try:
        from zdd.routing import read_table

        table = read_table(config_dir)
    except Exception:
        return None
    active = table.get("active") if isinstance(table, dict) else None
    return active if isinstance(active, dict) else None


def active_route_is_forward(active: dict[str, Any] | None) -> bool:
    """Whether an ``active.json`` entry is a venue-forwarded host bridge."""
    if active is None:
        return False
    try:
        if int(active.get("port") or 0) <= 0:
            return False
    except (TypeError, ValueError):
        return False
    if active.get("forwarded") is True:
        return True
    return (
        active.get("pid") is None
        and "generation" not in active
        and "bind" not in active
    )


def _client_host(bind: Any) -> str:
    if bind in ("0.0.0.0", "", None):
        return "127.0.0.1"
    if bind == "::":
        return "::1"
    return str(bind)


def _listening(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.25):
            return True
    except OSError:
        return False


def forwarded_route_base_url(
    config_dir: str | Path,
    *,
    verify_listener: bool = False,
) -> str | None:
    """Return the base URL for a forwarded active route, including legacy rows.

    Older venue launchers wrote ``{"port": N}`` without the ``bind`` field that
    ``zdd.routing.Endpoint`` now requires. Treat those as loopback forwards so
    clients never fall back to the configured/default local daemon port.
    """
    active = active_route(config_dir)
    if not active_route_is_forward(active):
        return None
    try:
        port = int(active["port"])
    except (KeyError, TypeError, ValueError):
        return None
    host = _client_host(active.get("bind"))
    if verify_listener and not _listening(host, port):
        return None
    from zdd.routing import format_authority

    return f"http://{format_authority(host, port)}"


#: Per-attempt bound for a forwarded route's ``/health`` probe. Some loopback
#: stacks (e.g. mirrored VM networking) hang a connect to an unbound port
#: instead of refusing it, so the timeout covers the connect as well.
FORWARD_PROBE_TIMEOUT_S = 2.0
#: A forward record younger than this may still be coming up (the venue
#: launcher writes ``active.json`` before its tunnel answers), so a daemon
#: start defers to the supervisor instead of taking the route over.
FORWARD_STALE_GRACE_S = 120.0

FORWARD_LIVE = "live"
FORWARD_PENDING = "pending"
FORWARD_STALE = "stale"


def probe_forwarded_route(
    active: dict[str, Any] | None,
    *,
    timeout: float = FORWARD_PROBE_TIMEOUT_S,
) -> str | None:
    """``None`` when the forwarded bridge answers ``GET /health`` with 200.

    Otherwise a short reason. A bare TCP accept is not enough: a tunnel
    endpoint can accept while nothing answers behind it.
    """
    import http.client

    try:
        port = int((active or {})["port"])
    except (KeyError, TypeError, ValueError):
        return "forward has no usable port"
    host = _client_host((active or {}).get("bind"))
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", "/health")
        status = conn.getresponse().status
    except (OSError, http.client.HTTPException) as exc:
        return f"{host}:{port} did not answer /health ({type(exc).__name__})"
    finally:
        conn.close()
    if status != 200:
        return f"{host}:{port} answered /health with HTTP {status}"
    return None


def assess_forwarded_route(
    config_dir: str | Path,
    active: dict[str, Any] | None = None,
    *,
    attempts: int = 3,
    interval: float = 1.0,
    grace: float = FORWARD_STALE_GRACE_S,
    probe=None,
    sleep=None,
    now=None,
) -> tuple[str, str]:
    """Classify a forwarded ``active`` route as live, pending or stale.

    A forward record carries no owner identity, so liveness is the only proof
    it still routes anywhere. ``stale`` means the forward failed every probe
    and its record is older than ``grace``: nothing will answer through it, so
    a local daemon may take the route over (a relaunched venue rewrites the
    forward, and that daemon then retires to it).
    """
    import time

    if active is None:
        active = active_route(config_dir)
    reason = "forward did not answer"
    for attempt in range(max(1, attempts)):
        if attempt:
            (sleep or time.sleep)(interval)
        failure = (probe or probe_forwarded_route)(active)
        if failure is None:
            return FORWARD_LIVE, ""
        reason = failure
    try:
        from zdd.routing import routing_table_path

        age = (now or time.time)() - routing_table_path(config_dir).stat().st_mtime
    except OSError:
        age = None
    if age is not None and age < grace:
        return FORWARD_PENDING, f"{reason}; record is {age:.0f}s old (grace {grace:.0f}s)"
    return FORWARD_STALE, reason


def publish_daemon_route_unless_forwarded(
    config_dir: str | Path,
    *,
    bind: str,
    port: int,
    pid: int,
    version: str | None,
):
    """Publish a local daemon route unless active.json is a venue forward.

    The forwarded-route refusal runs under zdd's routing lock immediately before
    publication, closing the race between a direct service start's early
    snapshot guard and its actual startup publication. A stale forward (no
    answer, past its grace) is demoted to ``previous`` instead of refused.
    """
    from zdd import routing

    def refuse_forward(active: dict | None) -> str | None:
        if active_route_is_forward(active):
            state, reason = assess_forwarded_route(config_dir, active, attempts=1)
            if state != FORWARD_STALE:
                return "active route is a venue-forwarded host bridge"
            logging.getLogger("agent-bridge").warning(
                "Reclaiming a stale forwarded route (%s); it is kept as previous", reason,
            )
        from .source_build import is_source_build_version

        if is_source_build_version(version):
            from .install_paths import install_dir
            from .source_start import _check_selection

            _check_selection(install_dir(), version)
        return None

    try:
        return routing.publish_active_with_previous_guarded(
            config_dir,
            bind=bind,
            port=port,
            pid=pid,
            version=version,
            demote_existing=True,
            expected_active=None,
            refuse_current=refuse_forward,
            require_expected_active=False,
        )
    except routing.ActivePublicationRefused as exc:
        raise ForwardedRouteRefused(str(exc)) from exc


def skip_forwarded_daemon_start(app: Any, exc: Exception) -> None:
    """Mark startup as a clean no-op when it races a venue-forwarded route."""
    message = (
        "agent-bridge startup skipped: active.json points at a "
        f"venue-forwarded host bridge ({exc})"
    )
    app.state.forwarded_skip = message
    logging.getLogger("agent-bridge").info(message)
    print(f"[agent-bridge] SKIP: {message}")
    server = getattr(app.state, "uvicorn_server", None)
    if server is not None:
        server.should_exit = True
