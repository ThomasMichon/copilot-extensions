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
from typing import Any, cast

from .client_errors import DispatchError

#: A resolved control bearer, a zero-argument resolver deferred until first
#: use, or ``None`` for no control authority.
ControlTokenSource = str | Callable[[], str | None] | None


def register_control_token_flags(parser: argparse.ArgumentParser) -> None:
    """Register remote/TCP control-bearer CLI flags (non-env surfaces preferred)."""
    parser.add_argument(
        "--control-token",
        help=(
            "separate control bearer for remote/TCP endpoints (prefer "
            "--control-token-file, --control-token-stdin, or --control-token-vault-ref; "
            "local same-user control uses OS-authenticated local IPC automatically)"
        ),
    )
    parser.add_argument(
        "--control-token-file",
        help="path to a protected file (0600 on POSIX) holding a remote/TCP control bearer",
    )
    parser.add_argument(
        "--control-token-stdin",
        action="store_true",
        help="read a remote/TCP control bearer line from stdin (STDIO pipe, never argv/env)",
    )
    parser.add_argument(
        "--control-token-vault-ref",
        help="agent-vault entry reference resolved directly on demand for remote/TCP control",
    )


def has_explicit_control_flag(args: object) -> bool:
    return bool(
        getattr(args, "control_token", None)
        or getattr(args, "control_token_file", None)
        or getattr(args, "control_token_stdin", False)
        or getattr(args, "control_token_vault_ref", None)
    )


def local_control_transport_for_args(
    args: object, *, use_shared_control: bool,
) -> Any | None:
    """Return an OS-authenticated local control transport when targeting the local coordinator."""
    if (
        use_shared_control
        or getattr(args, "url", None)
        or getattr(args, "shared", False)
        or has_explicit_control_flag(args)
    ):
        return None
    if os.environ.get("AGENT_DISPATCH_URL") or os.environ.get("AGENT_DISPATCH_ENDPOINT"):
        return None
    from . import config as cfg_mod
    from .local_control_ipc import LocalControlIPCTransport, discover_local_control_endpoint

    if cfg_mod.wsl_windows_client():
        return None
    ep = discover_local_control_endpoint(
        cfg_mod.run_dir(), routing_directory=cfg_mod.routing_dir(),
    )
    if ep is None:
        return None
    return LocalControlIPCTransport(ep)


def control_token_source(
    args: object, resolve: Callable[[], str | None], *, shared: bool = False,
) -> ControlTokenSource:
    """Resolve control authority from non-env CLI surfaces first, then debug/test-hook env.

    Precedence:
    1. ``--control-token-file`` (protected file, never argv/env)
    2. ``--control-token-stdin`` (STDIO pipe, never argv/env)
    3. ``--control-token-vault-ref`` (deferred direct ``agent-vault`` lookup)
    4. ``--control-token`` (legacy explicit CLI argument)
    5. ``resolve`` (legacy debug/test-hook env override; deferred for fetch commands)
    """
    from .local_control_ipc import (
        read_control_token_file,
        read_control_token_stdin,
        resolve_control_token_vault_ref,
    )

    token_file = getattr(args, "control_token_file", None)
    if token_file:
        token, err = read_control_token_file(token_file)
        if token is None:
            raise DispatchError(400, err or "invalid --control-token-file")
        return token
    if getattr(args, "control_token_stdin", False):
        token, err = read_control_token_stdin()
        if token is None:
            raise DispatchError(400, err or "invalid --control-token-stdin")
        return token
    vault_ref = getattr(args, "control_token_vault_ref", None)
    if vault_ref:
        ref = str(vault_ref)

        def _fetch_vault_ref() -> str | None:
            tok, _err = resolve_control_token_vault_ref(ref)
            return tok

        return _fetch_vault_ref
    explicit: str | None = getattr(args, "control_token", None)
    if explicit:
        return explicit
    direct_var = (
        "AGENT_DISPATCH_SHARED_CONTROL_TOKEN" if shared else "AGENT_DISPATCH_CONTROL_TOKEN"
    )
    if not os.environ.get(direct_var) and os.environ.get(direct_var + "_COMMAND"):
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
