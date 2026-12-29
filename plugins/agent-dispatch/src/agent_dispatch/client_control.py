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

import argparse
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from .client_errors import DispatchError

#: A resolved control bearer, a zero-argument resolver deferred until first
#: use, or ``None`` for no control authority.
ControlTokenSource = str | Callable[[], str | None] | None


def _discovered_installation_coordinator_url(*, token: str | None = None) -> str | None:
    """Return the selected installation's verified local coordinator URL, or None if unestablished."""
    from . import config as cfg_mod

    if (os.environ.get(cfg_mod.ENDPOINT_ENV) or "").strip():
        return None
    if cfg_mod._windows_application_discovery():
        from .windows_application_endpoint import selected_url

        return selected_url(
            cfg_mod.routing_dir(),
            cfg_mod.run_dir(),
            client_observation=True,
            token=token or cfg_mod.client_token(),
        )
    try:
        from .netinfo import is_wsl

        if is_wsl() and cfg_mod.wsl_windows_client():
            return None
        routed = cfg_mod._routing_url()
        if routed:
            return routed
        ep = cfg_mod._discover_local_endpoint()
        if ep is not None and ep.transport == "tcp":
            host, port = ep.tcp_host_port
            return f"http://{host}:{port}"
    except Exception:
        return None
    return None


def _forwarded_control_command_allowed(
    args: object,
    *,
    shared: bool,
    target_url: str | None,
    token: str | None,
) -> bool:
    """Allow a supervisor-forwarded local control command only for its bound installation."""
    from . import config as cfg_mod
    from .client_authority import client_authority
    from .install_paths import (
        CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV,
        _get_env_key,
        install_dir,
        normalized_path,
    )

    bound_raw = (_get_env_key(os.environ, CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV) or "").strip()
    if not bound_raw:
        return True
    if shared or getattr(args, "url", None) or getattr(args, "shared", False):
        return False
    if isinstance(args, argparse.Namespace):
        if client_authority(args) != "local":
            return False
    elif not getattr(args, "local", False):
        return False
    if not target_url:
        return False
    bound_root = Path(bound_raw).expanduser()
    if (
        normalized_path(install_dir()) != normalized_path(bound_root)
        or normalized_path(cfg_mod.routing_dir()) != normalized_path(bound_root)
        or normalized_path(cfg_mod.run_dir()) != normalized_path(bound_root / "run")
    ):
        return False
    discovered = _discovered_installation_coordinator_url(token=token)
    return bool(discovered and discovered.rstrip("/") == target_url.rstrip("/"))


def control_token_source(
    args: object,
    resolve: Callable[[], str | None],
    *,
    shared: bool = False,
    target_url: str | None = None,
    token: str | None = None,
) -> ControlTokenSource:
    """An explicit ``--control-token``, else ``resolve``, deferred only for a fetch command.

    A direct value (or no configured source) costs nothing, so it is resolved
    now; only ``AGENT_DISPATCH_[SHARED_]CONTROL_TOKEN_COMMAND`` is postponed
    until the first control call. When the command was supervisor-forwarded for
    a specific local installation, withhold it unless local discovery verifies
    that installation's own coordinator destination.
    """
    explicit: str | None = getattr(args, "control_token", None)
    if explicit:
        return explicit
    direct_var = (
        "AGENT_DISPATCH_SHARED_CONTROL_TOKEN" if shared else "AGENT_DISPATCH_CONTROL_TOKEN"
    )
    if not os.environ.get(direct_var) and os.environ.get(direct_var + "_COMMAND"):
        if not shared and not _forwarded_control_command_allowed(
            args, shared=shared, target_url=target_url, token=token,
        ):
            return None
        return resolve
    return resolve()


def preview_control_target(
    args: argparse.Namespace, *, shared_url: str | None, shared: Callable[[], str | None],
) -> tuple[str, ControlTokenSource]:
    """Bind preview to a named destination; never probe or guess a local listener."""
    from .client_authority import client_authority
    from .client_transport import validate_task_url
    from .task_worker_cli import task_worker

    if task_worker(args) is not None:
        raise DispatchError(403, "task authority cannot request a legacy waiter preview")
    authority = client_authority(args)
    if authority == "central":
        url = shared_url
    elif authority == "pinned_url":
        url = args.url
    elif authority == "legacy":
        url = os.environ.get("AGENT_DISPATCH_URL")
    else:
        url = None
    if not url:
        raise DispatchError(400, "preview requires an explicit coordinator URL or --shared")
    try:
        validate_task_url(url)
    except ValueError:
        raise DispatchError(400, "preview requires a valid HTTP coordinator URL") from None
    if shared_url and url.rstrip("/") == shared_url.rstrip("/"):
        return url, control_token_source(args, shared, shared=True)
    explicit = getattr(args, "control_token", None)
    if not isinstance(explicit, str) or not explicit:
        raise DispatchError(403, "a pinned preview URL requires explicit control credentials")
    return url, explicit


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
