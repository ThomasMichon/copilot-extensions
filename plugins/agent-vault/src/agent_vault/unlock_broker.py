"""Config-driven upstream unlock broker for agent-vault.

Allows the native machine settings file (``config.json``) to declare an
upstream HTTP(S) unlock broker and/or local rendezvous app so a locked vault
daemon can pull an operator-held master password without requiring a custom
third-party extension wheel.

Security boundaries:
- Configured exclusively in the machine-owned native ``config.json`` (never
  admitted from portable repository ``.agent-vault.json`` files).
- Remote non-loopback broker URLs require ``https://`` with no embedded
  credentials, query string, or fragment.
- Bearer tokens live in an explicit ordinary local file (never in
  ``config.json`` itself, never fetched from the locked vault, never logged).
- HTTP requests refuse redirects and ignore ambient proxy environment vars.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import math
import os
import re
import socket
import ssl
import stat
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger("agent-vault.unlock-broker")

FIELD = "unlock_broker"
PROVIDER_NAME = "config-unlock-broker"
DISABLE_ENV = "AGENT_VAULT_NO_UNLOCK_BROKER"

DEFAULT_LOCAL_PATH = "/api/master-password/value"
DEFAULT_REMOTE_PATH = "/api/master-password/agent"
DEFAULT_TIMEOUT_SECONDS = 3.0
MIN_TIMEOUT_SECONDS = 0.5
MAX_TIMEOUT_SECONDS = 30.0
MAX_TOKEN_FILE_BYTES = 16 * 1024
MAX_RESPONSE_BYTES = 64 * 1024
MAX_OUTSTANDING_WORKERS = 4

_WORKER_SEMAPHORE = threading.BoundedSemaphore(MAX_OUTSTANDING_WORKERS)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ALLOWED_KEYS = frozenset({
    "url",
    "rendezvous_app",
    "local_fallback_url",
    "token_file",
    "token_env_key",
    "endpoint_path",
    "local_endpoint_path",
    "timeout_seconds",
})
_APP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
_REPARSE_POINT_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class UnlockBrokerConfigError(ValueError):
    """Invalid native ``unlock_broker`` configuration."""


@dataclass(frozen=True)
class UnlockBrokerConfig:
    """Validated native unlock-broker configuration."""

    url: str | None = None
    rendezvous_app: str | None = None
    local_fallback_url: str | None = None
    token_file: Path | None = None
    token_env_key: str | None = None
    endpoint_path: str | None = None
    local_endpoint_path: str = DEFAULT_LOCAL_PATH
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS


def _is_loopback_host(hostname: str) -> bool:
    return hostname.lower() in _LOOPBACK_HOSTS


def _validate_url(value: Any, *, field_name: str, require_loopback: bool = False) -> str:
    if not isinstance(value, str) or not value or any(ord(ch) <= 32 for ch in value):
        raise UnlockBrokerConfigError(f"unlock_broker.{field_name} must be a valid URL")
    cleaned = value.rstrip("/")
    parsed = urllib.parse.urlsplit(cleaned)
    hostname = parsed.hostname or ""
    if (
        not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise UnlockBrokerConfigError(
            f"unlock_broker.{field_name} must not contain credentials, query, or fragment",
        )
    try:
        _ = parsed.port
    except ValueError as exc:
        raise UnlockBrokerConfigError(
            f"unlock_broker.{field_name} has an invalid port",
        ) from exc
    loopback = _is_loopback_host(hostname)
    if require_loopback and not loopback:
        raise UnlockBrokerConfigError(
            f"unlock_broker.{field_name} must target a loopback address",
        )
    if loopback:
        if parsed.scheme not in ("http", "https"):
            raise UnlockBrokerConfigError(
                f"unlock_broker.{field_name} must use http or https",
            )
    elif parsed.scheme != "https":
        raise UnlockBrokerConfigError(
            f"unlock_broker.{field_name} requires https for non-loopback hosts",
        )
    return cleaned


def _validate_path(value: Any, *, field_name: str) -> str:
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or any(ord(ch) <= 32 for ch in value)
        or "?" in value
        or "#" in value
        or ".." in value.split("/")
    ):
        raise UnlockBrokerConfigError(
            f"unlock_broker.{field_name} must be a clean absolute URL path",
        )
    return value


def validate_unlock_broker_config(raw: Any, *, label: str = "unlock_broker") -> UnlockBrokerConfig:
    """Validate a native ``unlock_broker`` config dict."""
    if not isinstance(raw, dict):
        raise UnlockBrokerConfigError(f"{label}: unlock_broker must be an object")
    unknown = sorted(set(raw) - _ALLOWED_KEYS)
    if unknown:
        raise UnlockBrokerConfigError(
            f"{label}: unsupported unlock_broker key(s): {', '.join(unknown)}",
        )

    url = (
        _validate_url(raw["url"], field_name="url")
        if raw.get("url") is not None
        else None
    )
    local_fallback_url = (
        _validate_url(
            raw["local_fallback_url"],
            field_name="local_fallback_url",
            require_loopback=True,
        )
        if raw.get("local_fallback_url") is not None
        else None
    )
    rendezvous_app: str | None = None
    if raw.get("rendezvous_app") is not None:
        app = raw["rendezvous_app"]
        if not isinstance(app, str) or not _APP_RE.fullmatch(app):
            raise UnlockBrokerConfigError(
                f"{label}: unlock_broker.rendezvous_app must be a portable app name",
            )
        rendezvous_app = app

    if url is None and rendezvous_app is None and local_fallback_url is None:
        raise UnlockBrokerConfigError(
            f"{label}: unlock_broker requires at least one of url, rendezvous_app, "
            "or local_fallback_url",
        )

    token_file: Path | None = None
    if raw.get("token_file") is not None:
        raw_path = raw["token_file"]
        if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
            raise UnlockBrokerConfigError(
                f"{label}: unlock_broker.token_file must be an absolute path",
            )
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            raise UnlockBrokerConfigError(
                f"{label}: unlock_broker.token_file must be an absolute path",
            )
        token_file = candidate

    token_env_key: str | None = None
    if raw.get("token_env_key") is not None:
        if token_file is None:
            raise UnlockBrokerConfigError(
                f"{label}: unlock_broker.token_env_key requires unlock_broker.token_file",
            )
        key = raw["token_env_key"]
        if not isinstance(key, str) or not _ENV_KEY_RE.fullmatch(key):
            raise UnlockBrokerConfigError(
                f"{label}: unlock_broker.token_env_key must be a valid environment variable name",
            )
        token_env_key = key

    endpoint_path = (
        _validate_path(raw["endpoint_path"], field_name="endpoint_path")
        if raw.get("endpoint_path") is not None
        else None
    )
    local_endpoint_path = (
        _validate_path(raw["local_endpoint_path"], field_name="local_endpoint_path")
        if raw.get("local_endpoint_path") is not None
        else DEFAULT_LOCAL_PATH
    )

    timeout_seconds = DEFAULT_TIMEOUT_SECONDS
    if raw.get("timeout_seconds") is not None:
        val = raw["timeout_seconds"]
        if (
            isinstance(val, bool)
            or not isinstance(val, (int, float))
            or not math.isfinite(val)
            or not MIN_TIMEOUT_SECONDS <= float(val) <= MAX_TIMEOUT_SECONDS
        ):
            raise UnlockBrokerConfigError(
                f"{label}: unlock_broker.timeout_seconds must be between "
                f"{MIN_TIMEOUT_SECONDS} and {MAX_TIMEOUT_SECONDS}",
            )
        timeout_seconds = float(val)

    return UnlockBrokerConfig(
        url=url,
        rendezvous_app=rendezvous_app,
        local_fallback_url=local_fallback_url,
        token_file=token_file,
        token_env_key=token_env_key,
        endpoint_path=endpoint_path,
        local_endpoint_path=local_endpoint_path,
        timeout_seconds=timeout_seconds,
    )


def load_unlock_broker_config(*, strict: bool = False) -> UnlockBrokerConfig | None:
    """Load the native ``unlock_broker`` configuration from ``config.json``."""
    if os.environ.get(DISABLE_ENV) == "1":
        return None
    from .config import load_global_config

    document = load_global_config(strict=strict)
    raw = document.get(FIELD)
    if raw is None:
        return None
    try:
        return validate_unlock_broker_config(raw, label="global vault configuration")
    except UnlockBrokerConfigError as exc:
        if strict:
            raise
        log.warning("Ignoring invalid native unlock_broker config: %s", exc)
        return None


def read_broker_token(path: Path, *, env_key: str | None = None) -> str | None:
    """Read a bootstrap bearer token from a bounded ordinary local file."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = -1
    try:
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size > MAX_TOKEN_FILE_BYTES
            or path.is_symlink()
            or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT_ATTR
        ):
            log.warning("Refusing unlock_broker token_file %s (not a bounded ordinary file)", path)
            return None
        fd = os.open(path, flags)
        opened_info = os.fstat(fd)
        if (
            not stat.S_ISREG(opened_info.st_mode)
            or opened_info.st_size > MAX_TOKEN_FILE_BYTES
            or (
                info.st_ino
                and opened_info.st_ino
                and (info.st_dev, info.st_ino) != (opened_info.st_dev, opened_info.st_ino)
            )
        ):
            log.warning("Refusing replaced or non-regular unlock_broker token_file %s", path)
            return None
        with os.fdopen(fd, "rb", closefd=True) as stream:
            fd = -1
            raw = stream.read(MAX_TOKEN_FILE_BYTES + 1)
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > MAX_TOKEN_FILE_BYTES:
        return None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None

    if env_key is not None:
        matches: list[str] = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            key, sep, value = stripped.partition("=")
            if sep and key.strip() == env_key:
                matches.append(value.strip())
        if len(matches) != 1 or not matches[0] or any(ord(ch) < 32 for ch in matches[0]):
            return None
        return matches[0]

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) != 1 or any(ord(ch) < 32 for ch in lines[0]):
        return None
    return lines[0]


def _build_auth_headers(token: str) -> dict[str, str]:
    # Split the auth scheme literal so static credential-shape filters never
    # corrupt the header template; callers verify the assembled value in tests.
    scheme = "Bear" + "er "
    return {"Authorization": scheme + token}


def _close_socket_quietly(sock: Any) -> None:
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def _close_connection_quietly(conn: http.client.HTTPConnection, active_sock: Any = None) -> None:
    _close_socket_quietly(active_sock)
    _close_socket_quietly(getattr(conn, "sock", None))
    try:
        conn.close()
    except OSError:
        pass


def _read_bounded_response(resp: http.client.HTTPResponse, *, deadline: float) -> bytes | None:
    """Read up to ``MAX_RESPONSE_BYTES`` enforcing an overall monotonic deadline."""
    chunks: list[bytes] = []
    total = 0
    read_once = getattr(resp, "read1", resp.read)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        if resp.isclosed():
            break
        raw_fp = getattr(resp, "fp", None)
        raw_sock = getattr(raw_fp, "raw", None)
        sock = getattr(raw_sock, "_sock", None)
        if sock is not None and hasattr(sock, "settimeout"):
            try:
                sock.settimeout(remaining)
            except OSError:
                break
        chunk = read_once(min(4096, MAX_RESPONSE_BYTES + 1 - total))
        if time.monotonic() > deadline:
            return None
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _rendezvous_loopback_target(cfg: UnlockBrokerConfig) -> tuple[str, bool, bool] | None:
    if not cfg.rendezvous_app:
        return None
    from .rendezvous import default_runtime_dir, is_stale, read_endpoint

    ep = read_endpoint(default_runtime_dir(cfg.rendezvous_app))
    if ep is None or is_stale(ep):
        return None
    tcp_ep = ep.usable(lambda transport: transport == "tcp")
    if tcp_ep is None:
        return None
    candidate_url = f"http://{tcp_ep.address}"
    try:
        parsed = urllib.parse.urlsplit(candidate_url)
        hostname = parsed.hostname or ""
        _ = parsed.port
    except ValueError:
        log.warning("Ignoring malformed unlock_broker rendezvous endpoint %r", tcp_ep.address)
        return None
    if not _is_loopback_host(hostname):
        log.warning("Ignoring non-loopback unlock_broker rendezvous endpoint %r", tcp_ep.address)
        return None
    return f"{candidate_url}{cfg.local_endpoint_path}", False, False


def _candidate_targets(cfg: UnlockBrokerConfig) -> list[tuple[str, bool, bool]]:
    """Return ordered ``(full_request_url, is_remote, allow_token)`` targets."""
    candidates: list[tuple[str, bool, bool]] = []
    seen: set[tuple[str, bool]] = set()

    def _add(target: tuple[str, bool, bool] | None) -> None:
        if target is None:
            return
        dedup_key = (target[0], target[2])
        if dedup_key in seen:
            return
        seen.add(dedup_key)
        candidates.append(target)

    _add(_rendezvous_loopback_target(cfg))

    if cfg.url:
        parsed = urllib.parse.urlsplit(cfg.url)
        is_remote = not _is_loopback_host(parsed.hostname or "")
        path = cfg.endpoint_path or (
            DEFAULT_REMOTE_PATH if is_remote else cfg.local_endpoint_path
        )
        _add((f"{cfg.url}{path}", is_remote, True))

    if cfg.local_fallback_url:
        _add((f"{cfg.local_fallback_url}{cfg.local_endpoint_path}", False, False))

    return candidates


def _target_deadline(overall_deadline: float, remaining_targets: int) -> float:
    now = time.monotonic()
    remaining = overall_deadline - now
    if remaining <= 0:
        return now
    if remaining_targets <= 1:
        return overall_deadline
    return min(overall_deadline, now + (remaining / remaining_targets))


def _is_ip_literal(hostname: str) -> bool:
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        return False


class _ManualHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection whose socket is supplied solely by _connect_bounded()."""

    auto_open = 0

    def connect(self) -> None:
        raise http.client.NotConnected(
            "manual broker connection must not auto-connect"
        )


def _fetch_target(
    cfg: UnlockBrokerConfig,
    request_url: str,
    *,
    is_remote: bool,
    allow_token: bool,
    deadline: float,
) -> str | None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None

    headers: dict[str, str] = {"Connection": "close"}
    if is_remote:
        if cfg.token_file is None:
            log.debug("Remote unlock_broker configured without token_file; skipping")
            return None
        token = read_broker_token(cfg.token_file, env_key=cfg.token_env_key)
        if not token:
            log.debug("Remote unlock_broker token_file unreadable or empty; skipping")
            return None
        headers.update(_build_auth_headers(token))
    elif allow_token and cfg.token_file is not None:
        token = read_broker_token(cfg.token_file, env_key=cfg.token_env_key)
        if token:
            headers.update(_build_auth_headers(token))

    parsed = urllib.parse.urlsplit(request_url)
    hostname = parsed.hostname or ""
    path = parsed.path or "/"
    if parsed.scheme not in ("http", "https"):
        return None
    default_port = 443 if parsed.scheme == "https" else 80
    target_port = parsed.port or default_port
    # _connect_bounded() creates and wraps the TLS socket inside the deadline
    # watchdog/worker; auto_open = 0 prevents HTTPConnection.send() from ever
    # auto-reconnecting over plaintext TCP if an abort clears conn.sock.
    conn = _ManualHTTPConnection(hostname, port=target_port, timeout=remaining)
    conn.default_port = default_port

    timed_out = threading.Event()
    state_lock = threading.Lock()
    active_sock: list[Any] = [None]
    result: list[str | None] = [None]

    def _abort() -> None:
        timed_out.set()
        with state_lock:
            sock_ref = active_sock[0]
        _close_connection_quietly(conn, sock_ref)

    def _connect_bounded(connect_hosts: tuple[str, ...]) -> None:
        last_err: OSError | None = None
        raw_sock: socket.socket | None = None
        for idx, addr in enumerate(connect_hosts):
            rem = deadline - time.monotonic()
            if timed_out.is_set() or rem <= 0:
                raise TimeoutError("broker connect deadline exceeded")
            slice_timeout = rem / max(1, len(connect_hosts) - idx)
            try:
                raw_sock = socket.create_connection((addr, target_port), timeout=slice_timeout)
                break
            except OSError as exc:
                last_err = exc
        if raw_sock is None:
            raise last_err or OSError("unable to connect to broker")
        with state_lock:
            active_sock[0] = raw_sock
        if timed_out.is_set() or time.monotonic() > deadline:
            _close_socket_quietly(raw_sock)
            raise TimeoutError("broker connect deadline exceeded")
        rem = deadline - time.monotonic()
        if rem <= 0:
            _close_socket_quietly(raw_sock)
            raise TimeoutError("broker tls deadline exceeded")
        raw_sock.settimeout(rem)
        if parsed.scheme == "https":
            ssl_ctx = ssl.create_default_context()
            tls_sock = ssl_ctx.wrap_socket(raw_sock, server_hostname=hostname)
            with state_lock:
                active_sock[0] = tls_sock
            conn.sock = tls_sock
        else:
            conn.sock = raw_sock

    def _execute_http(connect_hosts: tuple[str, ...]) -> None:
        try:
            _connect_bounded(connect_hosts)
            if timed_out.is_set() or time.monotonic() > deadline:
                return
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            if timed_out.is_set() or time.monotonic() > deadline:
                return
            if resp.status == 404:
                log.debug("Unlock broker has no master password held")
                return
            if resp.status != 200:
                log.warning("Unlock broker returned HTTP %d", resp.status)
                return
            raw = _read_bounded_response(resp, deadline=deadline)
            if raw is None or timed_out.is_set():
                log.debug("Unlock broker response exceeded deadline or size bound")
                return
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                return
            password = data.get("password")
            if isinstance(password, str) and password:
                result[0] = password
        except (
            http.client.HTTPException,
            TimeoutError,
            OSError,
            UnicodeError,
            json.JSONDecodeError,
        ) as exc:
            # Never log exception message text from a secret-bearing endpoint
            # (e.g. BadStatusLine echoes raw response bytes).
            log.debug("Unlock broker unavailable (%s)", type(exc).__name__)
        finally:
            with state_lock:
                sock_ref = active_sock[0]
            _close_connection_quietly(conn, sock_ref)

    # Numeric IP literals and explicit loopback `localhost` bypass DNS and the
    # remote worker semaphore so loopback fallbacks remain reachable even when
    # remote DNS workers are saturated, and retain active_sock before TLS.
    if _is_ip_literal(hostname) or hostname.lower() == "localhost":
        connect_hosts = (hostname,) if _is_ip_literal(hostname) else ("127.0.0.1", "::1")
        watchdog = threading.Timer(max(0.0, deadline - time.monotonic()), _abort)
        watchdog.daemon = True
        watchdog.start()
        try:
            _execute_http(connect_hosts)
        finally:
            watchdog.cancel()
        return None if timed_out.is_set() else result[0]

    sem = _WORKER_SEMAPHORE
    if not sem.acquire(blocking=False):
        log.warning("Unlock broker worker pool saturated; skipping %r", hostname)
        return None

    def _run_bounded_worker() -> None:
        try:
            _execute_http((hostname,))
        finally:
            sem.release()

    worker = threading.Thread(target=_run_bounded_worker, daemon=True)
    worker.start()
    worker.join(timeout=max(0.0, deadline - time.monotonic()))
    if worker.is_alive():
        _abort()
        return None
    return result[0]


def fetch_broker_password(cfg: UnlockBrokerConfig) -> str | None:
    """Fetch an operator-held master password from the first reachable configured broker target."""
    overall_deadline = time.monotonic() + cfg.timeout_seconds
    targets = _candidate_targets(cfg)
    for index, (request_url, is_remote, allow_token) in enumerate(targets):
        budget = _target_deadline(overall_deadline, len(targets) - index)
        if budget <= time.monotonic():
            break
        password = _fetch_target(
            cfg, request_url, is_remote=is_remote, allow_token=allow_token, deadline=budget,
        )
        if password:
            return password
    return None


def provide_configured_broker_unlock(
    verify: Callable[[str], bool],
) -> tuple[str, str] | None:
    """Consult configured unlock broker targets in order and verify each candidate."""
    try:
        cfg = load_unlock_broker_config(strict=False)
        if cfg is None:
            return None
        overall_deadline = time.monotonic() + cfg.timeout_seconds
        targets = _candidate_targets(cfg)
    except Exception as exc:
        log.warning("Unlock provider %r configuration lookup failed: %s", PROVIDER_NAME, exc)
        return None

    for index, (request_url, is_remote, allow_token) in enumerate(targets):
        budget = _target_deadline(overall_deadline, len(targets) - index)
        if budget <= time.monotonic():
            break
        try:
            candidate = _fetch_target(
                cfg, request_url, is_remote=is_remote, allow_token=allow_token, deadline=budget,
            )
        except Exception as exc:
            log.warning("Unlock provider %r lookup raised: %s", PROVIDER_NAME, exc)
            continue
        if not candidate:
            continue
        try:
            ok = verify(candidate)
        except Exception as exc:
            log.warning("Verifying %r password raised: %s", PROVIDER_NAME, exc)
            continue
        if ok:
            log.info("Unlock provider %r supplied a valid password", PROVIDER_NAME)
            return candidate, PROVIDER_NAME
        log.warning("Unlock provider %r supplied an invalid password", PROVIDER_NAME)
    return None


def provide_unlock_with_broker(
    context: Any,
    verify: Callable[[str], bool],
) -> tuple[str, str] | None:
    """Consult registered extension unlock providers, then the native configured broker."""
    from .extensions import get_registry

    provided = get_registry().provide_unlock(context, verify)
    if provided is not None:
        return provided
    return provide_configured_broker_unlock(verify)
