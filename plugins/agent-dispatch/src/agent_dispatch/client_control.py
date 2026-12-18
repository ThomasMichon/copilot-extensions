"""Lazily-resolved control bearer for :class:`DispatchClient`.

The control bearer authorizes only a few managed transitions (producer scope
handoffs, evaluator registrations, event notes, ...). Resolving it can run
``AGENT_DISPATCH_CONTROL_TOKEN_COMMAND`` -- typically a credential CLI whose
own startup costs far more than the command that needs the token. A fresh
one-shot process that never makes a control call (an ``emitter tick``
acquiring its schedule lease and creating tasks, a ``list``) must not pay for
that fetch, so the client accepts a zero-argument resolver and calls it at
most once, on the first request that actually needs control authority.
"""

from __future__ import annotations

import ipaddress
import os
import threading
from collections.abc import Callable
from typing import Any, cast
from urllib.parse import urlsplit

from .client_errors import DispatchError

#: A resolved control bearer, a zero-argument resolver deferred until first
#: use, or ``None`` for no control authority.
ControlTokenSource = str | Callable[[], str | None] | None


def control_token_source(
    args: object, resolve: Callable[[], str | None], *, shared: bool = False,
) -> ControlTokenSource:
    """An explicit ``--control-token``, else ``resolve``, deferred only for a fetch command.

    A direct value (or no configured source) costs nothing, so it is resolved
    now; only ``AGENT_DISPATCH_[SHARED_]CONTROL_TOKEN_COMMAND`` is postponed
    until the first control call.
    """
    explicit: str | None = getattr(args, "control_token", None)
    if explicit:
        return explicit
    direct_var = (
        "AGENT_DISPATCH_SHARED_CONTROL_TOKEN" if shared else "AGENT_DISPATCH_CONTROL_TOKEN"
    )
    if not os.environ.get(direct_var) and os.environ.get(direct_var + "_COMMAND"):
        return resolve
    return resolve()


def preview_control_source(
    args: object, url: str, *, authority: str, shared_url: str | None,
    local: Callable[[], str | None], shared: Callable[[], str | None],
) -> ControlTokenSource:
    """Resolve the control credential only for its configured destination."""
    if authority == "central" or (
        authority != "local" and shared_url and url.rstrip("/") == shared_url.rstrip("/")
    ):
        return control_token_source(args, shared, shared=True)
    explicit = getattr(args, "control_token", None)
    if isinstance(explicit, str) and explicit:
        return explicit
    has_discovery_override = bool(os.environ.get("AGENT_DISPATCH_ENDPOINT")) or (
        authority == "legacy" and bool(os.environ.get("AGENT_DISPATCH_URL"))
    )
    if authority in {"local", "legacy"} and not has_discovery_override:
        try:
            target = urlsplit(url)
            loopback = (
                target.scheme in {"http", "https"} and target.username is None
                and ipaddress.ip_address(target.hostname or "").is_loopback
            )
        except ValueError:
            loopback = False
        if loopback:
            return control_token_source(args, local)
    raise DispatchError(
        403, "a nonlocal or pinned preview URL requires explicit control credentials",
    )


class LazyControlTokenMixin:
    """``_control_token``/``_control_headers``, mixed into ``DispatchClient``."""

    _control_token_source: ControlTokenSource = None
    _control_token_lock: threading.Lock | None = None

    def _init_control_token(self, source: ControlTokenSource) -> None:
        self._control_token_source = source
        self._control_token_lock = threading.Lock() if callable(source) else None

    @property
    def _control_token(self) -> str | None:
        source = self._control_token_source
        if not callable(source):
            return source
        with self._control_token_lock or threading.Lock():
            source = self._control_token_source
            if callable(source):
                source = self._control_token_source = source()
        return source

    @_control_token.setter
    def _control_token(self, value: ControlTokenSource) -> None:
        self._init_control_token(value)

    def _control_headers(self) -> dict[str, str]:
        token = self._control_token
        if not token:
            return {}
        scheme = "Bear" + "er "
        return {"Authorization": scheme + token}

    def control_readiness(self, *, timeout: float | None = None) -> dict[str, Any]:
        """Verify control authority against the read-only ``GET /control-readiness`` guard."""
        options: dict[str, Any] = {"timeout": timeout} if timeout is not None else {}
        client = cast(Any, self)
        return cast(
            dict[str, Any],
            client._unwrap(
                client._http.get("/control-readiness", headers=self._control_headers(), **options)
            ),
        )
