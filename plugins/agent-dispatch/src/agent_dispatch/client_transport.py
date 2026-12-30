"""Connect-retry wrapper around ``httpx.Client`` for ``DispatchClient``.

Split out of ``client.py`` to keep that module under its grandfathered
module-size ceiling.
"""

from __future__ import annotations

import contextlib
import json
import os
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx


def validate_task_url(base_url: str) -> None:
    try:
        parsed = urlsplit(base_url)
        valid = (
            parsed.scheme in {"http", "https"} and parsed.hostname and parsed.port != 0
            and parsed.username is None and parsed.password is None
            and not parsed.query and not parsed.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("task authority requires a pinned HTTP coordinator without credentials")


def make_http_client(
    base_url: str, *, token: str | None, control_token: object,
    task_token: str | None, timeout: float, transport: httpx.BaseTransport | None,
    tunnel: object,
) -> ConnectRetryClient:
    scheme = "Bear" + "er "
    headers = {"Authorization": scheme + token} if token else {}
    if task_token is not None:
        if not task_token or token is not None or control_token is not None or tunnel is not None:
            raise ValueError("task credentials require an exclusive pinned HTTP client")
        validate_task_url(base_url)
        from .task_scope import TASK_SCOPE_HEADER

        headers = {TASK_SCOPE_HEADER: task_token}
    return ConnectRetryClient(
        base_url=base_url.rstrip("/"), headers=headers, timeout=timeout,
        transport=transport, verify=not base_url.lower().startswith("http://"),
        trust_env=task_token is None and transport is None, follow_redirects=False,
    )


def default_connect_retries() -> int:
    """Default connection-level retries every ``DispatchClient`` request gets.
    Scoped to *connection* failures only -- refused/reset/unreachable before
    any byte of the request reached the server -- never a request that
    already arrived (a slow/hung response past ``timeout`` is a read failure,
    not a connect failure, and is never retried here). That is the
    safe-to-retry window: a caller that first confirms a coordinator is live
    (e.g. the CLI's own ``has_live_local_coordinator()``) immediately before
    constructing a client can still land in the gap between that check and
    this request's actual connect if the coordinator cycles (e.g. a
    self-retire-on-supersession cutover) in between -- producing a bare
    ``ConnectError`` with no automatic recovery, even though nothing was ever
    sent to the old generation and retrying against the new one is always
    safe. Overridable via ``AGENT_DISPATCH_HTTP_CONNECT_RETRIES``.
    """
    try:
        return max(0, int(os.environ.get("AGENT_DISPATCH_HTTP_CONNECT_RETRIES", "2")))
    except (TypeError, ValueError):
        return 2


def default_idempotent_retries() -> int:
    """Default retries for a request that already carries an idempotency key
    (e.g. :meth:`DispatchClient.steer`) and times out waiting for the
    response -- distinct from :func:`default_connect_retries`, which only
    ever covers a bare connect failure.

    A ``submit_steer``-style write is a single fast local transaction, but
    the *full round trip* can still exceed ``timeout`` under heavy load even
    though the write already landed and committed (confirmed live: a
    client-reported failure whose task nonetheless showed the answer already
    recorded). A plain read-timeout is otherwise never safe to retry -- it
    cannot distinguish "never reached the server" from "reached, processed,
    and committed, but the response was never seen" -- so this budget is
    reserved for calls that supply an idempotency key the coordinator can
    dedup against, never applied generically. Overridable via
    ``AGENT_DISPATCH_HTTP_IDEMPOTENT_RETRIES``.
    """
    try:
        return max(0, int(os.environ.get("AGENT_DISPATCH_HTTP_IDEMPOTENT_RETRIES", "2")))
    except (TypeError, ValueError):
        return 2


def presented_credentials(request: httpx.Request) -> set[str]:
    """Complete credential-bearing values a request carried: each header
    value, the credential after an ``Authorization`` scheme, and every string
    in a decoded JSON body (e.g. ``producer_capability``)."""
    values: set[str] = set()
    for name, value in request.headers.items():
        values.add(value)
        if name.lower() == "authorization" and " " in value:
            values.add(value.split(" ", 1)[1])
    try:
        body = json.loads(request.content) if request.content else None
    except (httpx.RequestNotRead, ValueError):
        body = None
    pending = [body]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            values.add(item)
        elif isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return values


def forget_rejected_credentials(response: httpx.Response) -> None:
    """On a ``401``/``403``, evict cached command-fetched credentials the
    request presented (bearer header or body field such as a producer
    capability), so the next use re-fetches instead of reusing a rotated or
    revoked value until the cache TTL expires."""
    if response.status_code not in (401, 403):
        return
    from .token_cache import forget_presented

    forget_presented(presented_credentials(response.request))


def _clamp_stream_timeout(
    timeout: float | None,
    remaining_fn: Callable[[], float | None],
    exc_type: type[httpcore.TimeoutException],
) -> float | None:
    remaining = remaining_fn()
    if remaining is None:
        return timeout
    if remaining <= 0.0:
        raise exc_type("dispatch request deadline exceeded")
    return remaining if timeout is None else min(timeout, remaining)


class _DeadlineNetworkStream(httpcore.NetworkStream):
    """Wraps an ``httpcore.NetworkStream`` to enforce an absolute monotonic deadline on every socket I/O."""

    def __init__(
        self,
        stream: httpcore.NetworkStream,
        remaining_fn: Callable[[], float | None],
    ) -> None:
        self._stream = stream
        self._remaining = remaining_fn

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        eff = _clamp_stream_timeout(timeout, self._remaining, httpcore.ReadTimeout)
        return self._stream.read(max_bytes, timeout=eff)

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        eff = _clamp_stream_timeout(timeout, self._remaining, httpcore.WriteTimeout)
        self._stream.write(buffer, timeout=eff)

    def close(self) -> None:
        self._stream.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        eff = _clamp_stream_timeout(timeout, self._remaining, httpcore.ConnectTimeout)
        tls_stream = self._stream.start_tls(
            ssl_context, server_hostname=server_hostname, timeout=eff,
        )
        return _DeadlineNetworkStream(tls_stream, self._remaining)

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)


class _DeadlineNetworkBackend(httpcore.NetworkBackend):
    """Wraps an ``httpcore.NetworkBackend`` so fresh and pooled streams honor ``ConnectRetryClient.deadline_scope``."""

    def __init__(
        self,
        inner: httpcore.NetworkBackend,
        remaining_fn: Callable[[], float | None],
    ) -> None:
        self._inner = inner
        self._remaining = remaining_fn

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        eff = _clamp_stream_timeout(timeout, self._remaining, httpcore.ConnectTimeout)
        stream = self._inner.connect_tcp(
            host,
            port,
            timeout=eff,
            local_address=local_address,
            socket_options=socket_options,
        )
        return _DeadlineNetworkStream(stream, self._remaining)

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        eff = _clamp_stream_timeout(timeout, self._remaining, httpcore.ConnectTimeout)
        stream = self._inner.connect_unix_socket(
            path, timeout=eff, socket_options=socket_options,
        )
        return _DeadlineNetworkStream(stream, self._remaining)

    def sleep(self, seconds: float) -> None:
        eff = _clamp_stream_timeout(seconds, self._remaining, httpcore.PoolTimeout)
        self._inner.sleep(seconds if eff is None else eff)


class ConnectRetryClient(httpx.Client):
    """``httpx.Client`` that retries a bare connect failure a bounded number
    of times before giving up.

    Overrides ``send()`` -- the single choke point every public method
    (``get``/``post``/``request``/...) routes through -- instead of supplying
    a custom ``transport``. Passing an explicit ``transport`` to ``httpx.
    Client`` disables its own environment-proxy discovery entirely
    (``allow_env_proxies = trust_env and transport is None``), silently
    breaking ``HTTP_PROXY``/``HTTPS_PROXY``/``NO_PROXY`` for a remote/shared
    coordinator. Retrying here instead leaves Client's normal transport and
    proxy-mount construction completely untouched -- this class changes only
    how many times a bare ``httpx.ConnectError`` is retried, never how a
    request is built or routed.
    """

    def __init__(
        self, *args: Any, connect_retries: int | None = None, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self._connect_retries = (
            connect_retries if connect_retries is not None else default_connect_retries()
        )
        self._deadline_local = threading.local()
        self._install_deadline_backends()

    def _install_deadline_backends(self) -> None:
        transports: list[Any] = [self._transport, *self._mounts.values()]
        for transport in transports:
            set_rem = getattr(transport, "set_remaining_deadline", None)
            if callable(set_rem):
                set_rem(self.remaining_deadline)
            pool = getattr(transport, "_pool", None)
            backend = getattr(pool, "_network_backend", None)
            if (
                pool is not None
                and isinstance(backend, httpcore.NetworkBackend)
                and not isinstance(backend, _DeadlineNetworkBackend)
            ):
                pool._network_backend = _DeadlineNetworkBackend(
                    backend, self.remaining_deadline,
                )

    def _deadline_stack(self) -> list[tuple[float, Callable[[], float]]]:
        stack: list[tuple[float, Callable[[], float]]] | None = getattr(
            self._deadline_local, "stack", None,
        )
        if stack is None:
            stack = []
            self._deadline_local.stack = stack
        return stack

    def remaining_deadline(self) -> float | None:
        """Remaining monotonic seconds in the tightest active deadline scope, or None."""
        stack: list[tuple[float, Callable[[], float]]] | None = getattr(
            self._deadline_local, "stack", None,
        )
        if not stack:
            return None
        return float(min(deadline - monotonic() for deadline, monotonic in stack))

    @contextlib.contextmanager
    def deadline_scope(
        self,
        deadline: float,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> Iterator[None]:
        """Bound every request and retry on this thread by an absolute monotonic deadline."""
        stack = self._deadline_stack()
        stack.append((deadline, monotonic))
        try:
            yield
        finally:
            stack.pop()

    def _clamp_request_timeout(
        self,
        request: httpx.Request,
        base_timeout: dict[str, float | None],
        remaining: float,
    ) -> None:
        clamped: dict[str, float | None] = {}
        for key in ("connect", "read", "write", "pool"):
            val = base_timeout.get(key)
            clamped[key] = remaining if val is None else min(float(val), remaining)
        request.extensions = {**request.extensions, "timeout": clamped}

    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        attempts = self._connect_retries + 1
        delay = 0.1
        has_deadline = self.remaining_deadline() is not None
        orig_ext_timeout = request.extensions.get("timeout")
        base_timeout: dict[str, float | None] = (
            dict(orig_ext_timeout)
            if isinstance(orig_ext_timeout, dict)
            else self.timeout.as_dict()
        )
        caller_stream = bool(kwargs.get("stream", False))
        for attempt in range(attempts):
            remaining = self.remaining_deadline()
            if remaining is not None:
                if remaining <= 0.0:
                    raise httpx.ReadTimeout(
                        "dispatch request deadline exceeded", request=request,
                    )
                self._clamp_request_timeout(request, base_timeout, remaining)
            try:
                if has_deadline and not caller_stream:
                    response = super().send(request, **{**kwargs, "stream": True})
                    try:
                        chunks: list[bytes] = []
                        for chunk in response.iter_bytes():
                            chunks.append(chunk)
                            rem_body = self.remaining_deadline()
                            if rem_body is not None and rem_body <= 0.0:
                                raise httpx.ReadTimeout(
                                    "dispatch request deadline exceeded",
                                    request=request,
                                )
                        response._content = b"".join(chunks)
                    except BaseException:
                        response.close()
                        raise
                else:
                    response = super().send(request, **kwargs)
            except httpx.ConnectError:
                if attempt == attempts - 1:
                    raise
                rem_retry = self.remaining_deadline()
                if rem_retry is not None and rem_retry <= delay:
                    raise httpx.ConnectTimeout(
                        "dispatch request deadline exceeded", request=request,
                    ) from None
                time.sleep(delay)
                delay = min(delay * 2, 1.0)
                continue
            forget_rejected_credentials(response)
            return response
        raise AssertionError("unreachable")  # pragma: no cover
