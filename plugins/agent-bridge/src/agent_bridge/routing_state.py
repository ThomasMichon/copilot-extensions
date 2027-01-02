"""Agent-bridge routing-table helpers that preserve forwarded venue routes."""

from __future__ import annotations

import logging
import re
import socket
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from zdd.routing import Endpoint

    from .retirement_store import StoragePublication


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
    except (TypeError, ValueError, OverflowError):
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
    if active is None or not active_route_is_forward(active):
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


#: Upper bound on a ``/health`` response body read through a forward.
FORWARD_PROBE_MAX_BYTES = 64 * 1024


def _http_get_within(
    host: str, port: int, path: str, deadline: float, max_bytes: int
) -> tuple[int, bytes]:
    """One HTTP/1.0 GET whose connect, headers and body all finish by ``deadline``.

    Per-operation socket timeouts alone would let a peer that trickles bytes
    keep the request alive indefinitely, so every wait is clamped to the time
    left and the response is capped at ``max_bytes``.
    """
    import time

    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("deadline exceeded")
        return left

    with socket.create_connection((host, port), timeout=remaining()) as sock:
        sock.settimeout(remaining())
        sock.sendall(
            f"GET {path} HTTP/1.0\r\nHost: {host}\r\nAccept: application/json\r\n"
            "Connection: close\r\n\r\n".encode("ascii")
        )
        buf = bytearray()
        while True:
            sock.settimeout(remaining())
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
            if len(buf) > max_bytes:
                raise ValueError("response too large")
    head, sep, body = bytes(buf).partition(b"\r\n\r\n")
    match = re.match(rb"HTTP/\d(?:\.\d)? (\d{3})", head)
    if not sep or match is None:
        raise ValueError("malformed HTTP response")
    return int(match.group(1)), body


def probe_forwarded_route(
    active: dict[str, Any] | None,
    *,
    timeout: float = FORWARD_PROBE_TIMEOUT_S,
) -> str | None:
    """``None`` when a ready agent-bridge answers ``GET /health`` through the forward.

    Otherwise a short reason. A bare TCP accept is not enough: a tunnel
    endpoint can accept while nothing answers behind it, and an unrelated
    service or an unready (passive) bridge must not count as the host bridge.
    ``timeout`` bounds the whole exchange, not each socket operation.
    """
    import json
    import time

    try:
        port = int((active or {})["port"])
    except (KeyError, TypeError, ValueError):
        return "forward has no usable port"
    host = _client_host((active or {}).get("bind"))
    try:
        status, raw = _http_get_within(
            host, port, "/health", time.monotonic() + timeout, FORWARD_PROBE_MAX_BYTES
        )
    except (OSError, ValueError) as exc:
        return f"{host}:{port} did not answer /health ({type(exc).__name__})"
    if status != 200:
        return f"{host}:{port} answered /health with HTTP {status}"
    try:
        body = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        return f"{host}:{port} /health is not JSON"
    if not isinstance(body, dict) or body.get("service") != "agent-bridge":
        return f"{host}:{port} /health is not an agent-bridge"
    if body.get("status") != "ok" or body.get("ready") is not True:
        return f"{host}:{port} agent-bridge is not ready"
    return None


def assess_forwarded_route(
    config_dir: str | Path,
    active: dict[str, Any] | None = None,
    *,
    attempts: int = 3,
    interval: float = 1.0,
    grace: float = FORWARD_STALE_GRACE_S,
    probe: Callable[[dict[str, Any] | None], str | None] | None = None,
    sleep: Callable[[float], None] | None = None,
    now: Callable[[], float] | None = None,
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


#: Where a reclaimed stale forward's routing table is kept for diagnosis.
STALE_FORWARD_SUFFIX = ".stale-forward"


def set_aside_stale_forward(
    config_dir: str | Path,
    expected_active: dict[str, Any],
    *,
    lock_timeout: float = 5.0,
    grace: float = FORWARD_STALE_GRACE_S,
    now: Callable[[], float] | None = None,
) -> bool:
    """Move a stale forward's ``active.json`` aside so a local daemon can publish.

    Runs under zdd's routing lock and only when ``active`` is still a forward,
    still equals the record the caller assessed, and the table is still older than ``grace``
    (a relaunched venue may have just rewritten it, possibly with identical
    contents, so the freshness check is repeated under the lock). The forward is never demoted to ``previous``: it has no daemon
    identity, so predecessor retirement must not treat it as a local daemon.
    The whole table, including legacy ``{"port": N}`` rows that native
    validation rejects, is preserved beside it with ``STALE_FORWARD_SUFFIX``.
    """
    import os
    import time

    from zdd import routing

    path = routing.routing_table_path(config_dir)
    try:
        with routing.routing_lock(config_dir, deadline=time.monotonic() + lock_timeout):
            table = routing.read_table(config_dir, strict=True)
            if not isinstance(table, dict):
                return False
            active = table.get("active")
            if not isinstance(active, dict) or not active_route_is_forward(active):
                return False
            if active != expected_active:
                return False
            if (now or time.time)() - path.stat().st_mtime < grace:
                return False
            os.replace(path, path.with_name(path.name + STALE_FORWARD_SUFFIX))
    except (OSError, ValueError):
        return False
    return True


@dataclass(frozen=True)
class ClientRoute:
    base_url: str
    endpoint: Endpoint | None = None
    forwarded: bool = False


def resolve_client_route(root: Path) -> tuple[ClientRoute | None, bool]:
    """Read the selected route and whether publication evidence forbids static fallback."""
    from zdd import routing, storage_binding

    try:
        table = routing.read_table(root, strict=True) or {}
    except (OSError, ValueError):
        return None, True
    raw = table.get("active")
    if not isinstance(raw, dict):
        return None, raw is not None or any(
            table.get(slot) is not None for slot in ("previous", storage_binding.RETIREMENT_ONLY)
        )
    forwarded = active_route_is_forward(raw)
    if forwarded:
        raw = {**raw, "bind": _client_host(raw.get("bind"))}
    endpoint = routing.Endpoint.from_dict(raw)
    if endpoint is None or not 0 < endpoint.port <= 65535:
        return None, True
    return ClientRoute(endpoint.base_url, endpoint, forwarded), True


def revalidate_client_endpoint(
    client: Any, pinned: str | None, expected: ClientRoute | None = None,
) -> ClientRoute:
    """Return the dial target from the same observation that validated its selection."""
    from .client import BridgeRouteChanged

    root = client._routing_root
    if root is not None:
        route, bound = resolve_client_route(root)
        if bound:
            client._routing_bound = True
        if route is not None:
            selected = route.base_url
            if (pinned is not None and pinned.rstrip("/") != selected) or (
                expected is not None and expected != route
            ):
                raise BridgeRouteChanged("The pinned agent-bridge endpoint is no longer selected")
            if client._base != selected:
                client._daemon_proto = None
            client._base = selected
            client._forwarded_endpoint = selected if route.forwarded else None
            return route
        if client._routing_bound:
            client._base = ""
            client._daemon_proto = None
            raise BridgeRouteChanged("No current agent-bridge endpoint is selected")
    selected = client._base if pinned is None else pinned
    if not selected:
        raise BridgeRouteChanged(
            "No live dynamic agent-bridge endpoint is active in active.json "
            "(config.yaml sets port: 0; start it with `agent-bridge service start`)"
        )
    route = ClientRoute(selected)
    if expected is not None and expected != route:
        raise BridgeRouteChanged("The pinned agent-bridge endpoint is no longer selected")
    return route


def _retirement_publication_refusal(
    selection: StoragePublication, active: dict[str, Any] | None, held: Callable[[], bool],
) -> str | None:
    import errno
    from zdd import process_exit, routing, storage_binding

    from .retirement_recovery import recoverable_retirement_state
    from .retirement_store import STORE_UNCONFIRMED, same_retirement_store, storage_boundary

    root, database = selection.root, selection.database
    table = routing.read_table(root, strict=True) or {}
    raw = active if active is not None else storage_binding.predecessor_evidence(table)
    if raw is None:
        return None
    previous = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
    if previous is None or not isinstance(raw, dict) or active_route_is_forward(raw):
        return STORE_UNCONFIRMED
    boundary = storage_binding.storage_boundary(table, raw)
    exited = False
    enrolled = False
    if previous.pid is not None and previous.process_start_time:
        exited = process_exit.observe_original_exit(previous.pid, previous.process_start_time)
        try:
            expected_boundary = storage_boundary(root, database)
        except (OSError, ValueError):
            return STORE_UNCONFIRMED
        enrolled = same_retirement_store(database, previous, original_exited=exited)
        if not exited and held():
            return "Exact retirement keeps the current predecessor active" if enrolled else STORE_UNCONFIRMED
        if enrolled:
            try:
                if (
                    (exited and not recoverable_retirement_state(database))
                    or storage_boundary(root, database) != expected_boundary
                ):
                    return "Exact retirement state could not be verified" if exited else STORE_UNCONFIRMED
                selection.required_boundary = expected_boundary
            except (OSError, ValueError):
                return STORE_UNCONFIRMED
            return None
    elif (
        boundary is not None and previous.pid is None and previous.process_start_time is None
        and active is not None and previous.client_host in {"127.0.0.1", "::1"}
    ):
        if held():
            return STORE_UNCONFIRMED
        try:
            with socket.create_connection((previous.client_host, previous.port), timeout=.05):
                return STORE_UNCONFIRMED
        except OSError as exc:
            if exc.errno != errno.ECONNREFUSED and getattr(exc, "winerror", None) != 10061:
                return STORE_UNCONFIRMED
    else:
        return STORE_UNCONFIRMED
    try:
        if boundary is not None and storage_boundary(root, database) == boundary:
            if (
                recoverable_retirement_state(database, predecessor_exited=exited)
                and storage_boundary(root, database) == boundary
            ):
                selection.required_boundary = boundary
                return None
    except (OSError, RuntimeError, ValueError):
        pass
    return "Exact retirement keeps the current predecessor active" if enrolled else STORE_UNCONFIRMED


@dataclass(frozen=True)
class RouteRepair:
    table: dict[str, Any]
    promoted: Endpoint | None = None


def repair_retirement_safe_route(
    root: Path, database: Path, *, deadline: float | None = None,
) -> RouteRepair:
    """Keep the original writer row intact until guarded publication if custody is retained."""
    import time
    from zdd import process_exit, routing
    from .db_end_retirement import source_retirement_admission
    from .retirement_store import same_retirement_store

    def listening(endpoint: Endpoint) -> bool:
        if deadline is None:
            return routing._listening(endpoint.client_host, endpoint.port)
        left = deadline - time.monotonic()
        return left > 0 and routing._listening(
            endpoint.client_host, endpoint.port, timeout=min(routing._PROBE_TIMEOUT_S, left),
        )

    snapshot = routing.read_table(root, strict=True) or {}
    unchanged = RouteRepair(snapshot)
    if active_route_is_forward(snapshot.get("active")):
        return unchanged
    routing._validate_endpoint_rows(snapshot)
    try:
        database.stat()
    except FileNotFoundError:
        return unchanged

    active = routing.Endpoint.from_dict(snapshot.get("active") or {})
    previous = routing.Endpoint.from_dict(snapshot.get("previous") or {})
    if active is not None:
        if active.pid is None or not active.process_start_time or listening(active):
            return unchanged
        try:
            if not process_exit.observe_original_exit(active.pid, active.process_start_time):
                return unchanged
        except (OSError, RuntimeError, ValueError):
            return unchanged

    with ExitStack() as references:
        live_previous: Endpoint | None = None
        previous_reference: process_exit.ProcessExitReference | None = None
        if (
            previous is not None and previous.pid is not None and previous.pid > 0
            and (active is None or (active.pid != previous.pid and active.port != previous.port))
            and listening(previous)
        ):
            if not previous.process_start_time:
                return unchanged
            try:
                previous_reference = references.enter_context(process_exit.open_process(
                    previous.pid, previous.process_start_time,
                ))
            except (OSError, RuntimeError, ValueError):
                return unchanged
            live_previous = previous
        elif active is None:
            return unchanged

        lost_previous = False

        def recheck_previous(pid: int | None) -> bool:
            nonlocal lost_previous
            if previous_reference is None or pid != previous_reference.pid:
                return False
            try:
                if not previous_reference.wait(0.0):
                    return True
            except (OSError, RuntimeError, ValueError):
                pass
            lost_previous = True
            raise RuntimeError("previous route lost its pinned process")

        writer_timeout = .25 if deadline is None else min(.25, deadline - time.monotonic())
        if writer_timeout <= 0:
            return unchanged
        try:
            with source_retirement_admission(database, timeout=writer_timeout) as held:
                # Never wait for another route owner while holding the SQLite writer slot.
                with routing.routing_lock(root, deadline=time.monotonic()):
                    current = routing.read_table(root, strict=True) or {}
                    if (
                        current != snapshot
                        or (active is not None and not same_retirement_store(database, active, original_exited=True))
                        or (live_previous is not None and not same_retirement_store(database, live_previous))
                        or held()
                    ):
                        return RouteRepair(current)
                    healing = routing._reap_stale_active_unlocked(
                        root, service="agent-bridge",
                        listening=lambda host, port: (
                            live_previous is not None and (host, port) == (live_previous.client_host, live_previous.port)
                        ),
                        pid_alive=recheck_previous,
                    )
                    if lost_previous:
                        return unchanged
                    if str(healing.get("reason", "")).startswith("error:"):
                        raise RuntimeError(f"routing reconciliation failed: {healing['reason']}")
                    current = routing.read_table(root, strict=True) or {}
                    promoted = routing.Endpoint.from_dict(current.get("active") or {}) if healing["promoted_port"] else None
                    return RouteRepair(current, promoted)
        except routing.RoutingLockTimeout:
            return RouteRepair(routing.read_table(root, strict=True) or {})


class RetirementPublicationRouting:
    """Keep the assignment admission across ordinary deploy's guarded routing write."""

    def __init__(
        self, routing: Any, root: Path, database: Path, *, preflight: Callable[[], str | None] | None = None,
    ) -> None:
        self._wrapped, self._root, self._db = routing, root, database
        self._preflight = preflight
        self._published = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)

    def publish_active_with_previous_guarded(self, *args: Any, **kwargs: Any) -> Any:
        from .db_end_retirement import source_retirement_admission
        from .retirement_store import StoragePublication

        if self._published:
            return self._wrapped.publish_active_with_previous_guarded(*args, **kwargs)
        if self._preflight is not None and (reason := self._preflight()):
            raise self._wrapped.ActivePublicationRefused(reason)
        prior_guard = kwargs.pop("refuse_current", None)
        selection = StoragePublication(self._root, self._db)
        with source_retirement_admission(self._db) as held:
            def refuse(active: dict[str, Any] | None) -> str | None:
                reason = prior_guard(active) if prior_guard is not None else None
                return reason or _retirement_publication_refusal(selection, active, held)

            # The exact-end path takes the routing lock before touching assignment state.
            kwargs["lock_deadline"] = time.monotonic()
            kwargs["attest_storage"] = selection.attest
            result = self._wrapped.publish_active_with_previous_guarded(*args, refuse_current=refuse, **kwargs)
            self._published = True
            return result


def publish_daemon_route_unless_forwarded(
    config_dir: str | Path,
    *,
    bind: str,
    port: int,
    pid: int,
    version: str | None,
    source_retirement_held: Callable[[], bool] | None = None,
    source_retirement_db: Path | None = None,
) -> tuple[Endpoint, Endpoint | None]:
    """Publish a local daemon route unless active.json is a venue forward.

    The forwarded-route refusal runs under zdd's routing lock immediately before
    publication, closing the race between a direct service start's early
    snapshot guard and its actual startup publication. A stale forward is set
    aside by the start path (``set_aside_stale_forward``) before the daemon
    launches, so any forward seen here was written since and is refused.
    """
    from zdd import routing
    from .retirement_store import StoragePublication

    selection = StoragePublication(Path(config_dir), source_retirement_db) if source_retirement_db is not None else None

    def refuse_forward(active: dict[str, Any] | None) -> str | None:
        if active_route_is_forward(active):
            raise ForwardedRouteRefused("active route is a venue-forwarded host bridge")
        if source_retirement_held is not None:
            from .serving_reconcile import ServingReconcileError

            if selection is None:
                raise ServingReconcileError("retirement store is not bound")
            if refusal := _retirement_publication_refusal(selection, active, source_retirement_held):
                raise ServingReconcileError(refusal)
        from .source_build import is_source_build_version

        if version is not None and is_source_build_version(version):
            from .install_paths import install_dir
            from .source_start import _check_selection

            _check_selection(install_dir(), version)
        return None

    return routing.publish_active_with_previous_guarded(
        config_dir,
        bind=bind,
        port=port,
        pid=pid,
        version=version,
        attest_storage=selection.attest if selection is not None else None,
        demote_existing=True,
        expected_active=None,
        refuse_current=refuse_forward,
        require_expected_active=False,
        lock_deadline=time.monotonic() if source_retirement_held is not None else None,
    )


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
