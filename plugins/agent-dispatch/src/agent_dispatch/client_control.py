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
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from .client_errors import DispatchError

#: A resolved control bearer, a zero-argument resolver deferred until first
#: use, or ``None`` for no control authority.
ControlTokenSource = str | Callable[[], str | None] | None


def _verify_routing_instance(
    root: Path,
    table: dict[str, Any],
    key: str,
    raw: dict[str, Any],
    ep: Any,
    *,
    token: str | None,
) -> bool:
    """Prove the live listener at ``ep`` belongs to this installation's coordinator instance."""
    from zdd import routing

    from .source_start import _route_owner_state

    if type(ep.pid) is not int or ep.pid <= 0 or not ep.process_start_time:
        return False
    if _route_owner_state(ep) != "matching":
        return False
    if sys.platform == "win32":
        import ipaddress
        import socket

        from .windows_application_endpoint import OwnerUnresolved, _listener_pid

        host = ep.client_host
        if "%" in host or not 0 < ep.port <= 65535:
            return False
        try:
            try:
                resolved_host = str(ipaddress.ip_address(host.strip("[]")))
            except ValueError:
                addr = socket.getaddrinfo(host, ep.port, type=socket.SOCK_STREAM)[0][4][0]
                resolved_host = str(ipaddress.ip_address(addr))
            listener = _listener_pid(resolved_host, ep.port)
        except (OSError, OwnerUnresolved):
            return False
        if listener != ep.pid:
            return False
        return bool(
            _route_owner_state(ep) == "matching"
            and routing.read_table(root, strict=True) == table
        )
    from .coordinator_observation import ServingObservationError, _local_health

    try:
        payload = _local_health(ep.base_url, token=token, timeout=1.0)
    except (DispatchError, ServingObservationError, OSError):
        return False
    except Exception:
        return False
    slot = payload.get("slot")
    expected_role = "active" if key == "active" else None
    if not (
        payload.get("status") == "ok"
        and payload.get("version") == ep.version
        and isinstance(slot, dict)
        and (expected_role is None or slot.get("role") == expected_role)
        and type(slot.get("pid")) is int
        and slot["pid"] == ep.pid
        and slot.get("process_start_time") == ep.process_start_time
        and (key != "active" or slot.get("active") == raw)
    ):
        return False
    return bool(
        _route_owner_state(ep) == "matching"
        and routing.read_table(root, strict=True) == table
    )


def _resolve_local_verified_target(
    root: Path, *, token: str | None = None,
) -> tuple[str, bool]:
    """Resolve the local coordinator URL once, returning ``(url, instance_verified)``."""
    from . import config as cfg_mod

    if cfg_mod._windows_application_discovery():
        from .windows_application_endpoint import OwnerUnresolved, selected_url

        url = selected_url(
            cfg_mod.routing_dir(),
            cfg_mod.run_dir(),
            client_observation=True,
            token=token or cfg_mod.client_token(),
        )
        if url is None:
            raise OwnerUnresolved(
                "selected application active.json has no live coordinator; verify the Windows startup registration"
            )
        return url, True
    cfg = cfg_mod.load_config()
    try:
        from zdd import routing

        from .netinfo import is_wsl, resolve_wsl_client_url

        if is_wsl() and cfg_mod.wsl_windows_client():
            return resolve_wsl_client_url(cfg_mod._discovered_wsl_port(cfg.port)), False
        table = routing.read_table(root, strict=True)
        if isinstance(table, dict):
            for key in ("active", "previous"):
                raw = table.get(key)
                if not isinstance(raw, dict):
                    continue
                ep = routing.Endpoint.from_dict(raw)
                if ep is None:
                    continue
                if routing._listening(ep.client_host, ep.port):
                    verified = _verify_routing_instance(
                        root, table, key, raw, ep, token=token or cfg_mod.client_token(),
                    )
                    return ep.base_url, verified
                if key == "active" and ep.pid and routing._pid_alive(ep.pid):
                    return ep.base_url, False
        ep_rv = cfg_mod._discover_local_endpoint()
        if ep_rv is not None and ep_rv.transport == "tcp":
            host, port = ep_rv.tcp_host_port
            return f"http://{host}:{port}", False
    except Exception:
        return cfg.url, False
    return cfg.url, False


def _forwarded_bound_root(args: argparse.Namespace) -> Path | None:
    from . import config as cfg_mod
    from .client_authority import client_authority
    from .install_paths import (
        CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV,
        _get_env_key,
        install_dir,
        normalized_path,
    )

    bound_raw = (_get_env_key(os.environ, CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV) or "").strip()
    if (
        not bound_raw
        or getattr(args, "control_token", None)
        or os.environ.get("AGENT_DISPATCH_CONTROL_TOKEN")
        or not os.environ.get("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND")
        or getattr(args, "url", None)
        or getattr(args, "shared", False)
        or client_authority(args) != "local"
    ):
        return None
    bound_root = Path(bound_raw).expanduser()
    if (
        normalized_path(install_dir()) != normalized_path(bound_root)
        or normalized_path(cfg_mod.routing_dir()) != normalized_path(bound_root)
        or normalized_path(cfg_mod.run_dir()) != normalized_path(bound_root / "run")
        or (os.environ.get(cfg_mod.ENDPOINT_ENV) or "").strip()
    ):
        return None
    return bound_root


def ensure_or_resolve_forwarded_target(
    args: argparse.Namespace,
    *,
    ensure_local: Callable[[argparse.Namespace], None],
) -> tuple[str, str | None, bool] | None:
    """Reuse ownership-aware readiness on healthy forwarded ticks; start and rediscover if needed."""
    from . import config as cfg_mod
    from .windows_application_endpoint import OwnerUnresolved

    bound_root = _forwarded_bound_root(args)
    if bound_root is None:
        ensure_local(args)
        return None
    token = getattr(args, "token", None) or cfg_mod.client_token()
    try:
        url, verified = _resolve_local_verified_target(bound_root, token=token)
    except OwnerUnresolved:
        verified = False
        url = ""
    if verified:
        return url, token, True
    ensure_local(args)
    url, verified = _resolve_local_verified_target(bound_root, token=token)
    return url, token, verified


def resolve_forwarded_client_target(
    args: argparse.Namespace,
    *,
    resolve_default: Callable[..., tuple[str, str | None]],
    read_only: bool = False,
) -> tuple[str, str | None, bool]:
    """Resolve ``(url, token, instance_verified)`` in one pass without duplicate probes."""
    from . import config as cfg_mod

    bound_root = None if read_only else _forwarded_bound_root(args)
    if bound_root is None:
        url, tok = resolve_default(args, read_only=True) if read_only else resolve_default(args)
        return url, tok, False
    token = getattr(args, "token", None) or cfg_mod.client_token()
    url, verified = _resolve_local_verified_target(bound_root, token=token)
    return url, token, verified


def control_token_source(
    args: object,
    resolve: Callable[[], str | None],
    *,
    shared: bool = False,
    instance_verified: bool = False,
) -> ControlTokenSource:
    """An explicit ``--control-token``, else ``resolve``, deferred only for a fetch command.

    A direct value (or no configured source) costs nothing, so it is resolved
    now; only ``AGENT_DISPATCH_[SHARED_]CONTROL_TOKEN_COMMAND`` is postponed
    until the first control call. When the command was supervisor-forwarded for
    a specific local installation, withhold it unless discovery verified that
    installation's own coordinator instance.
    """
    from .install_paths import CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV, _get_env_key

    explicit: str | None = getattr(args, "control_token", None)
    if explicit:
        return explicit
    direct_var = (
        "AGENT_DISPATCH_SHARED_CONTROL_TOKEN" if shared else "AGENT_DISPATCH_CONTROL_TOKEN"
    )
    if not os.environ.get(direct_var) and os.environ.get(direct_var + "_COMMAND"):
        if (
            not shared
            and (_get_env_key(os.environ, CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV) or "").strip()
            and not instance_verified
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
