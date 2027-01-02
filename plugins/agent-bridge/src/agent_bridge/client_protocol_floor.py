"""Per-attempt protocol fences for versioned requests across daemon cutover."""

from __future__ import annotations

import re
import sys
import time
import urllib.parse
from functools import partial
from typing import TYPE_CHECKING, Any, Callable, cast

if TYPE_CHECKING:
    from .sessions_loading import LoadingRetry

_Request = Callable[..., dict[str, Any] | None]


def _normalize_version_for_426(value: str) -> str:
    base, plus, local = value.strip().partition("+")
    normalized = re.sub(r"[-_](?=(?:dev|post)\d+$)", ".", base, flags=re.IGNORECASE)
    normalized = re.sub(r"[-_.](?=(?:rc|a|b)\d+$)", "", normalized, flags=re.IGNORECASE).lower()
    return f"{normalized}+{local}" if plus else normalized


def _is_loopback_endpoint(endpoint: str) -> bool:
    if not endpoint:
        return True
    host = (urllib.parse.urlparse(endpoint).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _format_426_remediation(
    endpoint: str,
    *,
    health: dict[str, Any] | None = None,
    client_older: bool = False,
    forwarded: bool = False,
) -> str:
    """Return a version-skew note and restart remediation suffix for HTTP 426 errors."""
    skew_note = ""
    if isinstance(health, dict):
        raw_version = health.get("version")
        daemon_version = (
            raw_version.strip() if isinstance(raw_version, str) and raw_version.strip() else None
        )
        pkg = sys.modules.get(__package__ or "")
        raw_client = getattr(pkg, "__version__", None)
        client_version = (
            raw_client.strip() if isinstance(raw_client, str) and raw_client.strip() else None
        )
        if (
            daemon_version is not None
            and client_version is not None
            and _normalize_version_for_426(daemon_version)
            != _normalize_version_for_426(client_version)
        ):
            skew_note = f" (daemon {daemon_version}, client {client_version})"
    is_local = (not forwarded) and _is_loopback_endpoint(endpoint)
    if client_older:
        if is_local:
            action = "update the agent-bridge client or run 'agent-bridge service restart'"
        elif forwarded:
            action = "update the agent-bridge client or restart the host agent-bridge service"
        else:
            action = "update the agent-bridge client or restart the bridge service on the target host"
    elif is_local:
        action = "run 'agent-bridge service restart' to activate the current daemon version"
    elif forwarded:
        action = "restart the host agent-bridge service to activate the current daemon version"
    else:
        action = "restart the agent-bridge service on the target host"
    return f"{skew_note}; {action}"


def hold_protocol_floor(client: Any, floor: int) -> None:
    """Keep the protocol floor true for every attempt, including cutover retries."""
    client._request = protocol_floored_request(client, floor)


def negotiate_http_protocol(
    peer_version: int, peer_minimum: int, *, required: int = 1,
) -> int | None:
    """Select the highest shared HTTP contract supporting the required feature."""
    from .protocol import HTTP_PROTOCOL_MIN_SUPPORTED, HTTP_PROTOCOL_VERSION

    if peer_version < 1 or peer_minimum < 0 or peer_minimum > peer_version:
        return None
    low = max(HTTP_PROTOCOL_MIN_SUPPORTED, peer_minimum, required)
    high = min(HTTP_PROTOCOL_VERSION, peer_version)
    return high if low <= high else None


def connection_refused(exc: BaseException) -> bool:
    """Distinguish a refused connection from an ambiguously delivered request."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ConnectionRefusedError) or isinstance(
            getattr(cur, "reason", None), ConnectionRefusedError,
        ):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def protocol_floored_request(
    client: Any, floor: int, *, capabilities: dict[str, int] | None = None, bind_serving: bool = False,
) -> _Request:
    """Compose with an existing floor without hiding lower-floor retry loops."""
    request = client._request
    required = dict(capabilities or {})
    if isinstance(request, partial) and request.func is _request_with_floor:
        floor = max(floor, request.keywords["floor"])
        bind_serving = bind_serving or request.keywords["bind_serving"]
        for name, version in request.keywords["capabilities"].items():
            required[name] = max(version, required.get(name, 0))
        request = request.keywords["request"]
    return partial(
        _request_with_floor, client=client, floor=floor, request=request,
        capabilities=required, bind_serving=bind_serving,
    )


def request_after_protocol_check(client: Any, floor: int, *, bind_serving: bool = False) -> _Request:
    """Recheck a feature floor per attempt when discovery can change the target."""
    if getattr(client, "_reresolve", None) is not None:
        return protocol_floored_request(client, floor, bind_serving=bind_serving)
    return cast(_Request, client._request)


def _request_with_floor(
    method: str, path: str, *args: Any,
    client: Any, floor: int, request: _Request, capabilities: dict[str, int], bind_serving: bool,
    _on_request: Callable[[], None] | None = None,
    **kwargs: Any,
) -> dict[str, Any] | None:
    from .client import BridgeClientError, BridgeConnectionError
    from .client_read_budget import pause, remaining
    from .protocol import HTTP_PROTOCOL_MIN_SUPPORTED, HTTP_PROTOCOL_VERSION

    resolve = getattr(client, "_reresolve", None)
    revalidate = None
    route_changes: tuple[type[Exception], ...] = ()
    if getattr(client, "_routing_root", None) is not None:
        from .client import BridgeRouteChanged
        from .routing_state import revalidate_client_endpoint

        revalidate = revalidate_client_endpoint
        route_changes = (BridgeRouteChanged,)
    pin = kwargs.get("_endpoint")
    grace = getattr(client, "_connect_grace", 0.0)
    deadline = time.monotonic() + grace
    allow_retry = kwargs.get("allow_retry", True) and pin is None
    loading: LoadingRetry | None = None

    def recover_loading(exc: BridgeClientError) -> float | None:
        nonlocal loading, deadline
        if not allow_retry or exc.status != 503 or not getattr(exc, "sessions_loading", False):
            return None
        if loading is None:
            from .sessions_loading import LoadingRetry

            loading = LoadingRetry(grace)
        delay = loading.next_delay({"Retry-After": getattr(exc, "retry_after", None)})
        if delay is not None and loading.deadline is not None:
            deadline = max(deadline, loading.deadline)
        return delay

    def attempt(*a: Any, **k: Any) -> dict[str, Any] | None:
        # Native retries cannot bypass the fresh protocol check between attempts.
        k["allow_retry"] = False
        k["_endpoint"] = endpoint
        if route is not None:
            k["_route"] = route
        return request(*a, **k)

    retry_delay: float | None = None
    last_error: Exception | None = None
    while True:
        remaining()
        client._daemon_proto = None
        if retry_delay is not None:
            pause(retry_delay)
            retry_delay = None
            base = resolve() if resolve and revalidate is None else None
            if base:
                client._base = base.rstrip("/")
        endpoint = client._base if pin is None else pin
        try:
            route = revalidate(client, pin, kwargs.get("_route")) if revalidate is not None else None
            if route is not None:
                endpoint = route.base_url
            probe_timeout = getattr(client, "_passive_probe_timeout", None)
            health = attempt(
                "GET", "/health", **({"request_timeout": probe_timeout} if probe_timeout is not None else {}),
            ) or {}
            version = int(health.get("protocol_version") or 0)
            peer_minimum = int(health.get("min_protocol_version") or 0)
        except (BridgeConnectionError, OSError, TypeError, ValueError):
            unanswered = BridgeConnectionError(
                f"the bridge daemon at {endpoint} didn't answer a protocol check in time; "
                "the request was not sent",
            )
            if not allow_retry or time.monotonic() >= deadline:
                raise unanswered from None
            retry_delay, last_error = 0.5, last_error or unanswered
            continue
        except BridgeClientError as exc:
            if (retry_delay := recover_loading(exc)) is None:
                raise
            last_error = exc
            continue
        forwarded = (
            bool(endpoint)
            and getattr(client, "_forwarded_endpoint", None) == endpoint.rstrip("/")
        )
        if version < floor:
            raise BridgeClientError(
                426, f"the bridge daemon now at {endpoint} predates protocol "
                f"{floor}; not sending the request there"
                f"{_format_426_remediation(endpoint, health=health, forwarded=forwarded)}",
            )
        if negotiate_http_protocol(version, peer_minimum, required=floor) is None:
            remediation = _format_426_remediation(
                endpoint,
                health=health,
                client_older=peer_minimum > HTTP_PROTOCOL_VERSION,
                forwarded=forwarded,
            )
            raise BridgeClientError(
                426, "no compatible agent-bridge HTTP contract range "
                f"(client {HTTP_PROTOCOL_MIN_SUPPORTED}-{HTTP_PROTOCOL_VERSION}, "
                f"daemon {peer_minimum}-{version}, required {floor}); "
                f"the request was not sent{remediation}",
            )
        advertised = health.get("capabilities")
        for name, minimum in capabilities.items():
            actual = advertised.get(name) if isinstance(advertised, dict) else None
            if type(actual) is not int or actual < minimum:
                raise BridgeClientError(
                    426, f"the bridge daemon now at {endpoint} does not support "
                    f"required capability {name} version {minimum}; "
                    "the request was not sent"
                    f"{_format_426_remediation(endpoint, health=health, forwarded=forwarded)}",
                )
        if route is not None and route.forwarded and (bind_serving or method not in ("GET", "HEAD")):
            raise BridgeClientError(
                426, "the selected Bridge forward does not bind the serving daemon incarnation; "
                "the request was not sent",
            )
        if last_error is not None and time.monotonic() >= deadline:
            raise last_error
        remaining()
        try:
            if _on_request is not None:
                _on_request()
            return attempt(method, path, *args, **kwargs)
        except BridgeConnectionError as exc:
            if not allow_retry or time.monotonic() >= deadline or (
                method not in ("GET", "HEAD")
                and not isinstance(exc, route_changes)
                and not connection_refused(exc)
            ):
                raise
            retry_delay, last_error = 0.5, exc
        except BridgeClientError as exc:
            if exc.status == 503 and getattr(exc, "sessions_loading", False):
                if (retry_delay := recover_loading(exc)) is None:
                    raise
                last_error = exc
                continue
            detail = str(exc.detail).lower()
            retryable = (
                "drain" in detail or "initializing" in detail
                or (method in ("GET", "HEAD") and "merging" in detail)
            )
            if not allow_retry or exc.status != 503 or not retryable \
                    or time.monotonic() >= deadline:
                raise
            retry_delay, last_error = 0.5, exc
