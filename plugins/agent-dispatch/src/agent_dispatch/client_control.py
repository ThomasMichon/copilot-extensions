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
import io
import os
import stat
import sys
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

from .client_errors import DispatchError

#: A resolved control bearer, a zero-argument resolver deferred until first
#: use, or ``None`` for no control authority.
ControlTokenSource = str | Callable[[], str | None] | None

CONTROL_CREDENTIAL_ENV_KEYS = frozenset({
    "AGENT_DISPATCH_CONTROL_TOKEN",
    "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND",
    "AGENT_DISPATCH_SHARED_CONTROL_TOKEN",
    "AGENT_DISPATCH_SHARED_CONTROL_TOKEN_COMMAND",
    "_AGENT_DISPATCH_CONTROL_COMMAND_INSTALL_ROOT",
})
_MAX_TOKEN_FILE_BYTES = 16 * 1024


def strip_control_credential_env(
    env: Mapping[str, str], *, windows: bool | None = None,
) -> dict[str, str]:
    """Return a copy of ``env`` with Dispatch control-bearer variables removed."""
    is_win = (os.name == "nt") if windows is None else windows
    if is_win:
        return {k: v for k, v in env.items() if k.upper() not in CONTROL_CREDENTIAL_ENV_KEYS}
    return {k: v for k, v in env.items() if k not in CONTROL_CREDENTIAL_ENV_KEYS}


def _ordinary_regular_file(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not (getattr(info, "st_file_attributes", 0) & 0x400)
    )


def _is_valid_bearer_text(token: str) -> bool:
    return bool(token) and token.isascii() and "\r" not in token and "\n" not in token


def read_control_token_file(path: str | Path) -> tuple[str | None, str | None]:
    """Read a control bearer from a protected non-symlink regular file."""
    target = Path(path).expanduser()
    try:
        info = target.lstat()
    except OSError as exc:
        return None, f"cannot stat control token file ({exc.strerror or type(exc).__name__})"
    if not _ordinary_regular_file(info):
        return None, "control token file must be an ordinary regular file (no symlinks)"
    if info.st_size > _MAX_TOKEN_FILE_BYTES:
        return None, "control token file exceeds maximum size"
    getuid = getattr(os, "getuid", None)
    if getuid is not None:
        if info.st_uid != getuid():
            return None, "control token file is not owned by the current user"
        if info.st_mode & 0o077:
            return None, "control token file permissions must restrict group/other access (0600)"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        return None, f"cannot open control token file ({exc.strerror or type(exc).__name__})"
    try:
        with os.fdopen(fd, "rb") as stream:
            actual = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(actual.st_mode)
                or (actual.st_dev, actual.st_ino) != (info.st_dev, info.st_ino)
                or actual.st_size > _MAX_TOKEN_FILE_BYTES
            ):
                return None, "control token file changed during open"
            if getuid is not None:
                if actual.st_uid != getuid():
                    return None, "control token file is not owned by the current user"
                if actual.st_mode & 0o077:
                    return (
                        None,
                        "control token file permissions must restrict group/other access (0600)",
                    )
            elif sys.platform == "win32":
                from .local_control_ipc_win import verify_windows_private_token_file_handle

                acl_err = verify_windows_private_token_file_handle(stream.fileno())
                if acl_err is not None:
                    return None, acl_err
            raw = stream.read(_MAX_TOKEN_FILE_BYTES + 1)
    except OSError as exc:
        return None, f"cannot read control token file ({exc.strerror or type(exc).__name__})"
    if len(raw) > _MAX_TOKEN_FILE_BYTES:
        return None, "control token file exceeds maximum size"
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None, "control token file is not valid UTF-8"
    if not text:
        return None, "control token file is empty"
    if not _is_valid_bearer_text(text):
        return None, "control token file contains non-ASCII or multiline bearer text"
    return text, None


def read_control_token_stdin(
    stream: io.TextIOBase | Any | None = None,
) -> tuple[str | None, str | None]:
    """Read one control bearer line from stdin (STDIO pipe, never argv/env)."""
    src = sys.stdin if stream is None else stream
    try:
        raw = src.readline(_MAX_TOKEN_FILE_BYTES + 1)
    except OSError as exc:
        return None, f"cannot read control token from stdin ({exc.strerror or type(exc).__name__})"
    if len(raw) > _MAX_TOKEN_FILE_BYTES:
        return None, "control token on stdin exceeds maximum size"
    text = str(raw).strip()
    if not text:
        return None, "control token stdin is empty"
    if not _is_valid_bearer_text(text):
        return None, "control token on stdin contains non-ASCII or multiline bearer text"
    return text, None


def resolve_control_token_vault_ref(
    entry_ref: str,
    *,
    runner: Callable[..., Any] | None = None,
) -> tuple[str | None, str | None]:
    """Resolve a control bearer directly via ``agent-vault get <entry> password``."""
    import shutil
    import subprocess

    from agent_procutil import no_window_kwargs

    ref = entry_ref.strip()
    if not ref or "\0" in ref or "\r" in ref or "\n" in ref:
        return None, "invalid vault entry reference"
    exe = shutil.which("agent-vault")
    if not exe:
        return None, "agent-vault executable not found on PATH"
    run = subprocess.run if runner is None else runner
    try:
        proc = run(
            [exe, "get", ref, "password", "--require-running"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
            env=strip_control_credential_env(os.environ),
            **no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"vault reference lookup failed ({type(exc).__name__})"
    if int(proc.returncode) != 0:
        return None, f"agent-vault exited {proc.returncode}"
    lines = [line.strip() for line in str(proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        return None, "agent-vault returned empty output"
    token = lines[-1]
    if not _is_valid_bearer_text(token):
        return None, "agent-vault returned invalid bearer text"
    return token, None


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
        getattr(args, "control_token", None) is not None
        or getattr(args, "control_token_file", None) is not None
        or getattr(args, "control_token_stdin", False)
        or getattr(args, "control_token_vault_ref", None) is not None
    )


def explicit_control_token_source(args: object) -> ControlTokenSource:
    """Resolve only an explicit CLI control credential flag (never ambient env)."""
    if not has_explicit_control_flag(args):
        return None
    return control_token_source(args, lambda: None)


def local_control_transport_for_args(
    args: object, *, use_shared_control: bool,
) -> Any | None:
    """Return an OS-authenticated local control transport when targeting the local coordinator."""
    if (
        use_shared_control
        or getattr(args, "url", None)
        or getattr(args, "shared", False)
        or getattr(args, "token", None) is not None
        or getattr(args, "task_token", None) is not None
        or getattr(args, "task_token_file", None) is not None
        or has_explicit_control_flag(args)
    ):
        return None
    if os.environ.get("AGENT_DISPATCH_URL") or os.environ.get("AGENT_DISPATCH_ENDPOINT"):
        return None
    from . import config as cfg_mod
    from .local_control_ipc import LocalControlIPCTransport, discover_local_control_endpoint

    if cfg_mod.wsl_windows_client():
        return None
    run_directory = cfg_mod.run_dir()
    ep = discover_local_control_endpoint(
        run_directory, routing_directory=cfg_mod.routing_dir(),
    )
    if ep is None:
        return None
    return LocalControlIPCTransport(ep, run_directory=run_directory)


def read_cached_control_token_stdin(args: object) -> tuple[str | None, str | None]:
    """Read ``--control-token-stdin`` once per CLI invocation and cache on ``args``."""
    cached = getattr(args, "_cached_control_token_stdin", None)
    if isinstance(cached, tuple) and len(cached) == 2:
        return cast(tuple[str | None, str | None], cached)
    from .local_control_ipc import read_control_token_stdin as _read_stdin

    result = _read_stdin()
    try:
        cast(Any, args)._cached_control_token_stdin = result
    except (AttributeError, TypeError):
        pass
    return result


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
        resolve_control_token_vault_ref,
    )

    token_file = getattr(args, "control_token_file", None)
    if token_file is not None:
        if not isinstance(token_file, str) or not token_file.strip():
            raise DispatchError(400, "invalid --control-token-file")
        token, err = read_control_token_file(token_file)
        if token is None:
            raise DispatchError(400, err or "invalid --control-token-file")
        return token
    if getattr(args, "control_token_stdin", False):
        token, err = read_cached_control_token_stdin(args)
        if token is None:
            raise DispatchError(400, err or "invalid --control-token-stdin")
        return token
    vault_ref = getattr(args, "control_token_vault_ref", None)
    if vault_ref is not None:
        ref = str(vault_ref).strip()
        if not ref:
            raise DispatchError(400, "invalid --control-token-vault-ref")

        def _fetch_vault_ref() -> str | None:
            tok, _err = resolve_control_token_vault_ref(ref)
            return tok

        return _fetch_vault_ref
    explicit: str | None = getattr(args, "control_token", None)
    if explicit is not None:
        if not isinstance(explicit, str) or not explicit:
            raise DispatchError(400, "invalid --control-token")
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
    explicit = explicit_control_token_source(args)
    if explicit is None:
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
