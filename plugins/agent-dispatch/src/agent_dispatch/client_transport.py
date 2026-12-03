"""Connect-retry wrapper around ``httpx.Client`` for ``DispatchClient``.

Split out of ``client.py`` to keep that module under its grandfathered
module-size ceiling.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any
from urllib.parse import urlsplit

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
    base_url: str, *, token: str | None, control_token: str | None,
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
        trust_env=task_token is None, follow_redirects=False,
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

    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        attempts = self._connect_retries + 1
        delay = 0.1
        for attempt in range(attempts):
            try:
                response = super().send(request, **kwargs)
            except httpx.ConnectError:
                if attempt == attempts - 1:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 1.0)
                continue
            forget_rejected_credentials(response)
            return response
        raise AssertionError("unreachable")  # pragma: no cover
