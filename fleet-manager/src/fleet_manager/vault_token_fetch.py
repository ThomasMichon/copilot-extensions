"""Native Gateway machine-key-v1 Vault token fetch CLI helper.

Eliminates ad-hoc container ``fetch_token.py`` scripts by exposing a
fail-closed, stdlib + ``cryptography``/``joserfc`` client right inside
``fleet-manager`` (already installed in every suite container image).

Flow:
1. ``GET <origin>/_fleet/machine-challenge`` over TLS >= 1.2 (supporting
   optional loopback ``connect_host``/``connect_port`` while preserving
   canonical SNI and ``Host`` header).
2. Sign ``POST <prefix>/token-fetch`` with the container's P-256 key via
   :func:`fleet_manager.machine_identity.make_machine_proof`.
3. Validate the response and emit ``fleet-manager.forge-credential`` v1 JSON
   to a captured pipe (refusing interactive TTY stdout).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import ssl
import stat
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast
from urllib.parse import urlsplit

from .gateway_contract import ForgeScope, GatewayError, encode
from .gateway_vault_available import NORMAL_FETCH_CONTRACT
from .machine_identity import PROFILE as MACHINE_PROFILE
from .machine_identity import machine_headers, make_machine_proof
from .planning import PlanError, canonical, decode
from .private_state import create_private_file, private_directory, windows_private

GITHUB_API_BASE = "https://api.github.com"

FORGE_CREDENTIAL_SCHEMA = "fleet-manager.forge-credential"
FORGE_CREDENTIAL_VERSION = 1
DEFAULT_VAULT_PREFIX = "/api/v1/vault"
DEFAULT_TIMEOUT_SECONDS = 15.0
MAX_TIMEOUT_SECONDS = 60.0
DEFAULT_TOKEN_TTL_SECONDS = 300
DEFAULT_RETRY_503_ATTEMPTS = 2
_RETRY_503_DELAYS = (0.2, 0.5)
_MAX_RESPONSE_BYTES = 65536
_MAX_CACHE_ENTRY_BYTES = 32768
_CACHE_DIR_ENV = "FLEET_VAULT_TOKEN_CACHE_DIR"
_PREFIX_RE = re.compile(r"^/[A-Za-z0-9._~/-]{1,255}\Z")
_PRINTABLE_TOKEN_RE = re.compile(r"^[\x21-\x7e]{1,2048}\Z")
_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{43}\Z")
_ALLOWED_ACTIONS = frozenset({"get-github-token", "get-azure-token"})

ExchangeFn = Callable[[str, str, str, Mapping[str, str], bytes], tuple[int, bytes]]


class _WindowsLocking(Protocol):
    LK_NBLCK: int
    LK_UNLCK: int

    def locking(self, descriptor: int, mode: int, count: int, /) -> None: ...


class _PosixLocking(Protocol):
    LOCK_EX: int
    LOCK_NB: int
    LOCK_UN: int

    def flock(self, descriptor: int, operation: int, /) -> None: ...


def _configured_cache_dir() -> Path | None:
    env_dir = os.environ.get(_CACHE_DIR_ENV, "").strip()
    return Path(env_dir) if env_dir else None


def _is_reparse_point(path: Path) -> bool:
    if os.name != "nt":
        return False
    try:
        info = path.lstat()
        attrs = getattr(info, "st_file_attributes", 0)
        return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _open_verified_cache_dir(cache_dir: Path) -> int | None:
    """Validate an explicit private cache directory and return an open POSIX dir_fd (or None on Windows)."""
    if not cache_dir.is_absolute() or ".." in cache_dir.parts:
        raise PlanError("vault token cache_dir must be a canonical absolute path")
    if cache_dir.is_symlink() or _is_reparse_point(cache_dir):
        raise PlanError("vault token cache_dir must not be a symlink or reparse point")
    if os.name == "nt":
        try:
            cache_dir.parent.mkdir(parents=True, exist_ok=True)
            private_directory(cache_dir)
        except PlanError:
            raise
        except OSError:
            raise PlanError("vault token cache_dir could not be prepared privately") from None
        return None
    try:
        cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        raise PlanError("vault token cache_dir could not be prepared") from None
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(cache_dir, flags)
    except OSError:
        raise PlanError("vault token cache_dir must be an ordinary non-symlink directory") from None
    try:
        info = os.fstat(dir_fd)
        if not stat.S_ISDIR(info.st_mode):
            raise PlanError("vault token cache_dir must be an ordinary directory")
        if hasattr(os, "geteuid"):
            if info.st_uid != os.geteuid():
                raise PlanError("vault token cache_dir owner does not match current user")
            if stat.S_IMODE(info.st_mode) & 0o077:
                fchmod = getattr(os, "fchmod", None)
                try:
                    if fchmod is None:
                        raise OSError("fchmod unavailable")
                    fchmod(dir_fd, 0o700)
                    info = os.fstat(dir_fd)
                except OSError:
                    raise PlanError("vault token cache_dir permissions must be owner-private (0700)") from None
                if stat.S_IMODE(info.st_mode) & 0o077:
                    raise PlanError("vault token cache_dir permissions must be owner-private (0700)")
        return dir_fd
    except BaseException:
        os.close(dir_fd)
        raise


@contextlib.contextmanager
def _cache_key_lock(
    cache_dir: Path,
    dir_fd: int | None,
    cache_key: str,
    *,
    deadline: float,
) -> Iterator[None]:
    """Bounded cross-process single-flight lock per cache key; fails closed on timeout."""
    lock_name = f"{cache_key}.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        if dir_fd is not None:
            fd = os.open(lock_name, flags, 0o600, dir_fd=dir_fd)
        else:
            lock_path = cache_dir / lock_name
            if _is_reparse_point(lock_path) and lock_path.exists():
                raise PlanError("vault token cache lock must not be a reparse point")
            fd = os.open(lock_path, flags, 0o600)
    except PlanError:
        raise
    except OSError:
        raise PlanError("vault token cache lock could not be opened") from None
    locked = False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PlanError("vault token cache lock must be a regular file")
        if info.st_size == 0:
            os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)
        while True:
            try:
                if os.name == "nt":
                    import msvcrt as _msvcrt
                    msvcrt = cast(_WindowsLocking, _msvcrt)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl as _fcntl
                    fcntl = cast(_PosixLocking, _fcntl)
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise PlanError("vault token cache lock timed out") from None
                time.sleep(min(0.02, max(0.001, deadline - time.monotonic())))
        yield
    finally:
        try:
            if locked:
                os.lseek(fd, 0, os.SEEK_SET)
                if os.name == "nt":
                    import msvcrt as _msvcrt
                    msvcrt = cast(_WindowsLocking, _msvcrt)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl as _fcntl
                    fcntl = cast(_PosixLocking, _fcntl)
                    fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(fd)


def _reuse_margin_seconds(minted_at: int, expires_at: int) -> int:
    ttl = max(0, expires_at - minted_at)
    if ttl > 10:
        return min(60, max(5, ttl // 5))
    return max(1, ttl // 2)


def _read_cached_credential(
    cache_dir: Path,
    dir_fd: int | None,
    cache_name: str,
    *,
    expected_forge: Mapping[str, Any],
    now: int,
) -> dict[str, Any] | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        if dir_fd is not None:
            fd = os.open(cache_name, flags, dir_fd=dir_fd)
        else:
            cache_path = cache_dir / cache_name
            if not cache_path.exists() or _is_reparse_point(cache_path):
                return None
            fd = os.open(cache_path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_CACHE_ENTRY_BYTES:
            return None
        if os.name == "nt":
            try:
                windows_private(cache_dir / cache_name, descriptor=fd)
            except (PlanError, OSError):
                return None
        elif hasattr(os, "geteuid") and (info.st_uid != os.geteuid() or (stat.S_IMODE(info.st_mode) & 0o077)):
            return None
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(_MAX_CACHE_ENTRY_BYTES + 1)
        if len(raw) > _MAX_CACHE_ENTRY_BYTES:
            return None
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    if (
        not isinstance(doc, dict)
        or doc.get("schema") != FORGE_CREDENTIAL_SCHEMA
        or doc.get("version") != FORGE_CREDENTIAL_VERSION
        or doc.get("forge") != dict(expected_forge)
    ):
        return None
    token = doc.get("token")
    expires_at = doc.get("expires_at")
    minted_at = doc.get("minted_at")
    if (
        not isinstance(token, str)
        or not 0 < len(token) <= 16384
        or any(not 33 <= ord(ch) < 127 for ch in token)
        or type(expires_at) is not int
        or type(minted_at) is not int
        or expires_at <= minted_at
    ):
        return None
    margin = _reuse_margin_seconds(minted_at, expires_at)
    if now + margin >= expires_at:
        return None
    return {
        "schema": FORGE_CREDENTIAL_SCHEMA,
        "version": FORGE_CREDENTIAL_VERSION,
        "token": token,
        "expires_at": expires_at,
        "forge": dict(expected_forge),
    }


def _write_cached_credential(
    cache_dir: Path,
    dir_fd: int | None,
    cache_name: str,
    credential: Mapping[str, Any],
    *,
    minted_at: int,
) -> None:
    entry = dict(credential)
    entry["minted_at"] = minted_at
    encoded = encode(entry)
    if len(encoded) > _MAX_CACHE_ENTRY_BYTES:
        return
    stage_name = f".{cache_name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        if dir_fd is not None:
            fd = os.open(stage_name, flags, 0o600, dir_fd=dir_fd)
            try:
                os.write(fd, encoded)
            finally:
                os.close(fd)
            os.replace(stage_name, cache_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        else:
            stage_path = cache_dir / stage_name
            fd = create_private_file(stage_path)
            try:
                os.write(fd, encoded)
            finally:
                os.close(fd)
            os.replace(stage_path, cache_dir / cache_name)
    except OSError:
        with contextlib.suppress(OSError):
            if dir_fd is not None:
                os.unlink(stage_name, dir_fd=dir_fd)
            else:
                (cache_dir / stage_name).unlink()


def _validate_https_origin(value: str) -> str:
    if not isinstance(value, str) or not value.startswith("https://") or len(value) > 512:
        raise PlanError("gateway origin must be a canonical https:// origin")
    if any(ord(ch) < 33 or ord(ch) > 126 or ch in "?#\\/" and ch != "/" for ch in value):
        raise PlanError("gateway origin contains unsupported characters")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path != ""
        or parsed.query != ""
        or parsed.fragment != ""
        or parsed.netloc != parsed.netloc.lower()
    ):
        raise PlanError("gateway origin must be a canonical https:// origin without path or query")
    return value


def _validate_prefix(value: str) -> str:
    if (
        not isinstance(value, str)
        or not _PREFIX_RE.fullmatch(value)
        or "//" in value
        or any(part in (".", "..") for part in value.split("/"))
    ):
        raise PlanError("vault path prefix must be a normalized URL prefix")
    return value.rstrip("/")


def _validate_token_str(value: str, label: str, *, min_len: int = 1, max_len: int = 2048) -> str:
    if (
        not isinstance(value, str)
        or not min_len <= len(value) <= max_len
        or not _PRINTABLE_TOKEN_RE.fullmatch(value)
    ):
        raise PlanError(f"invalid {label}")
    return value


def _read_ordinary_file(
    path: Path,
    *,
    label: str,
    limit: int = 16384,
    require_owner_private: bool = False,
) -> bytes:
    try:
        info = path.lstat()
    except OSError:
        raise PlanError(f"{label} file could not be read") from None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise PlanError(f"{label} must be an ordinary regular file")
    if require_owner_private and hasattr(os, "getuid"):
        if info.st_uid != os.getuid():
            raise PlanError(f"{label} owner does not match current user")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise PlanError(f"{label} permissions must be owner-private (0600)")
    try:
        raw = path.read_bytes()
    except OSError:
        raise PlanError(f"{label} file could not be read") from None
    if not raw or len(raw) > limit:
        raise PlanError(f"{label} file size is invalid")
    return raw


class _LoopbackSNIHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection supporting loopback tunnel override with canonical SNI."""

    def __init__(
        self,
        gateway_host: str,
        gateway_port: int,
        *,
        context: ssl.SSLContext,
        timeout: float,
        connect_host: str | None = None,
        connect_port: int | None = None,
    ) -> None:
        super().__init__(gateway_host, gateway_port, timeout=timeout, context=context)
        self._tls_context = context
        self._connect_host = connect_host
        self._connect_port = connect_port

    def connect(self) -> None:
        if self._connect_host is None and self._connect_port is None:
            super().connect()
            return
        target_host = self._connect_host or self.host
        target_port = self._connect_port or self.port
        raw_sock = socket.create_connection((target_host, target_port), self.timeout)
        try:
            self.sock = self._tls_context.wrap_socket(raw_sock, server_hostname=self.host)
        except BaseException:
            raw_sock.close()
            raise


def _https_exchange(
    gateway_origin: str,
    method: str,
    path: str,
    headers: Mapping[str, str],
    body: bytes,
    *,
    ca_file: Path | None,
    ca_data: str | None = None,
    connect_host: str | None,
    connect_port: int | None,
    timeout: float,
) -> tuple[int, bytes]:
    parsed = urlsplit(gateway_origin)
    assert parsed.hostname is not None
    port = parsed.port if parsed.port is not None else 443
    ca_str: str | None = None
    if ca_data is None and ca_file is not None:
        _read_ordinary_file(ca_file, label="gateway CA", limit=1024 * 1024)
        ca_str = str(ca_file)
    context = ssl.create_default_context(cafile=ca_str, cadata=ca_data)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    conn = _LoopbackSNIHTTPSConnection(
        parsed.hostname,
        port,
        context=context,
        timeout=timeout,
        connect_host=connect_host,
        connect_port=connect_port,
    )
    try:
        req_headers = {"Host": parsed.netloc, **dict(headers)}
        conn.request(method, path, body=body if body else None, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise PlanError("gateway response exceeded bounded byte limit")
        return int(resp.status), raw
    except PlanError:
        raise
    except (OSError, http.client.HTTPException, ssl.SSLError):
        raise PlanError("gateway TLS/HTTP exchange failed") from None
    finally:
        conn.close()


def _load_p256_jwk_bytes(key_bytes: bytes) -> Any:
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from joserfc.jwk import ECKey
    except ImportError as exc:
        raise PlanError("vault-token-fetch requires the auth/service-gateway extra") from exc
    try:
        loaded = serialization.load_pem_private_key(key_bytes, password=None)
    except (ValueError, TypeError):
        raise PlanError("machine proof key could not be decoded as PEM") from None
    if not isinstance(loaded, ec.EllipticCurvePrivateKey) or not isinstance(
        loaded.curve, ec.SECP256R1
    ):
        raise PlanError("machine proof key must be an EC P-256 private key")
    return ECKey.import_key(loaded)


def _load_p256_jwk(key_file: Path) -> Any:
    key_bytes = _read_ordinary_file(key_file, label="machine proof key", require_owner_private=True)
    return _load_p256_jwk_bytes(key_bytes)


@dataclass(frozen=True)
class VaultTokenFetchRequest:
    """Typed parameters for one machine-key-v1 Gateway Vault token acquisition.

    Supports both:
    - Gateway ``GatewayAccountFetch`` contract (``binding`` + ``controller_capabilities``
      mapping controller name -> capability file, sending ``{"fetch_contract", "binding", "sources"}``),
    - Direct Controller ``AccountSourceHandler`` contract (``source`` + ``capability_file``).
    """

    origin: str
    principal: str
    resource: str
    key_file: Path
    account: str
    installation_id: str
    repository: str
    source: str | None = None
    capability_file: Path | None = None
    binding: str | None = None
    controller_capabilities: Mapping[str, Path] | None = None
    prefix: str = DEFAULT_VAULT_PREFIX
    ca_file: Path | None = None
    recipient: str | None = None
    host: str = "github.com"
    action: str = "get-github-token"
    provider: str = "github"
    api_base: str | None = None
    permission: str = "observe"
    authentication: str = "bearer"
    azure_resource: str | None = None
    azure_tenant: str | None = None
    connect_host: str | None = None
    connect_port: int | None = None
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    allow_unattested_ttl_seconds: int | None = None
    cache_dir: Path | None = None
    retry_503_attempts: int = DEFAULT_RETRY_503_ATTEMPTS


def _read_capability_file(path: Path) -> str:
    cap_raw = _read_ordinary_file(
        path, label="vault capability", limit=4096, require_owner_private=True
    )
    try:
        capability = cap_raw.decode("ascii").strip()
    except UnicodeError:
        raise PlanError("vault capability file must be ASCII") from None
    return _validate_token_str(capability, "capability", min_len=32, max_len=2048)


def fetch_vault_forge_credential(
    request: VaultTokenFetchRequest,
    *,
    exchange: ExchangeFn | None = None,
    now_fn: Callable[[], int] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Acquire one short-lived forge credential via Gateway ``POST <prefix>/token-fetch``.

    When ``request.cache_dir`` is set, reuses valid cached credentials across
    invocations (keyed by every scope field plus capability and key digests)
    with a cross-process single-flight lock so concurrent consumers do not
    stampede the Gateway or vault relay.
    """
    gateway_origin = _validate_https_origin(request.origin)
    prefix = _validate_prefix(request.prefix)
    principal = _validate_token_str(request.principal, "principal", max_len=128)
    resource = _validate_token_str(request.resource, "resource", max_len=128)
    recipient = _validate_token_str(
        request.recipient or principal, "recipient", max_len=128
    )
    account = _validate_token_str(request.account, "account", max_len=128)
    host = _validate_token_str(request.host, "host", max_len=256)
    installation_id = _validate_token_str(request.installation_id, "installation_id", max_len=128)
    if request.action not in _ALLOWED_ACTIONS:
        raise PlanError("unsupported vault token action")
    if not (0 < request.timeout <= MAX_TIMEOUT_SECONDS):
        raise PlanError("timeout must be between 0 and 60 seconds")
    if request.allow_unattested_ttl_seconds is not None and not (
        1 <= request.allow_unattested_ttl_seconds <= DEFAULT_TOKEN_TTL_SECONDS
    ):
        raise PlanError("allow_unattested_ttl_seconds must be within 1..300")
    if type(request.retry_503_attempts) is not int or not (0 <= request.retry_503_attempts <= 5):
        raise PlanError("retry_503_attempts must be an integer in 0..5")
    if request.connect_host is not None and request.connect_host not in (
        "127.0.0.1",
        "localhost",
        "::1",
    ):
        raise PlanError("connect_host override is permitted only for loopback")
    if request.connect_port is not None and not (1 <= request.connect_port <= 65535):
        raise PlanError("connect_port must be in 1..65535")

    use_gateway_binding = request.binding is not None
    if use_gateway_binding:
        if request.source is not None or request.capability_file is not None:
            raise PlanError("cannot combine --binding with direct --source/--capability-file")
        binding_name = _validate_token_str(str(request.binding), "binding", max_len=128)
        if not request.controller_capabilities or len(request.controller_capabilities) > 32:
            raise PlanError("--binding requires 1..32 --controller-capability controller=file entries")
        sources_map: dict[str, str] = {}
        for ctrl_name, cap_path in sorted(request.controller_capabilities.items()):
            valid_ctrl = _validate_token_str(ctrl_name, "controller", max_len=128)
            sources_map[valid_ctrl] = _read_capability_file(cap_path)
        source_name: str | None = None
        direct_capability: str | None = None
    else:
        if request.source is None or request.capability_file is None:
            raise PlanError(
                "provide either --binding + --controller-capability or --source + --capability-file"
            )
        source_name = _validate_token_str(request.source, "source", max_len=128)
        direct_capability = _read_capability_file(request.capability_file)
        binding_name = None
        sources_map = {}

    effective_api_base = request.api_base
    if effective_api_base is None:
        if request.provider == "github":
            effective_api_base = GITHUB_API_BASE
        else:
            raise PlanError(f"--api-base is required for provider {request.provider}")
    try:
        scope = ForgeScope.load(
            {
                "provider": request.provider,
                "api_base": effective_api_base,
                "repository": request.repository,
                "permission": request.permission,
                "authentication": request.authentication,
            }
        )
    except GatewayError as exc:
        raise PlanError(f"invalid forge scope: {exc}") from None

    if request.action == "get-azure-token":
        if not request.azure_resource or not request.azure_tenant:
            raise PlanError("get-azure-token requires --azure-resource and --azure-tenant")
        expected_azure_resource: str | None = _validate_token_str(
            request.azure_resource, "azure_resource"
        )
        expected_azure_tenant: str | None = _validate_token_str(
            request.azure_tenant, "azure_tenant"
        )
    else:
        expected_azure_resource = None
        expected_azure_tenant = None

    scope_dict = scope.to_dict()
    deadline = time.monotonic() + request.timeout
    key_raw = _read_ordinary_file(
        request.key_file, label="machine proof key", require_owner_private=True
    )
    ca_digest: str | None = None
    ca_pem: str | None = None
    if request.ca_file is not None:
        ca_raw = _read_ordinary_file(request.ca_file, label="gateway CA", limit=1024 * 1024)
        ca_digest = hashlib.sha256(ca_raw).hexdigest()
        try:
            ca_pem = ca_raw.decode("ascii")
        except UnicodeError:
            raise PlanError("gateway CA bundle must be ASCII PEM") from None

    def _fetch_live() -> dict[str, Any]:
        jwk_key = _load_p256_jwk_bytes(key_raw)

        def _do_exchange(
            orig: str, method: str, path: str, hdrs: Mapping[str, str], body: bytes
        ) -> tuple[int, bytes]:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise PlanError("gateway vault token-fetch timed out")
            if exchange is not None:
                return exchange(orig, method, path, hdrs, body)
            return _https_exchange(
                orig,
                method,
                path,
                hdrs,
                body,
                ca_file=None,
                ca_data=ca_pem,
                connect_host=request.connect_host,
                connect_port=request.connect_port,
                timeout=min(request.timeout, remaining),
            )

        if use_gateway_binding:
            assert binding_name is not None
            payload_dict: dict[str, Any] = {
                "fetch_contract": NORMAL_FETCH_CONTRACT,
                "binding": binding_name,
                "sources": sources_map,
            }
        else:
            assert source_name is not None and direct_capability is not None
            payload_dict = {
                "source": source_name,
                "account": account,
                "recipient": recipient,
                "host": host,
                "action": request.action,
                "capability": direct_capability,
                "fetch_contract": NORMAL_FETCH_CONTRACT,
                "installationId": installation_id,
            }
        payload = canonical(payload_dict)
        target_path = f"{prefix}/token-fetch"
        sleeper = time.sleep if sleep_fn is None else sleep_fn

        fetch_status = 0
        fetch_raw = b""
        for attempt in range(request.retry_503_attempts + 1):
            ch_status, ch_raw = _do_exchange(
                gateway_origin,
                "GET",
                "/_fleet/machine-challenge",
                {"Accept": "application/json"},
                b"",
            )
            if ch_status != 200:
                raise PlanError(f"gateway machine-challenge failed with HTTP {ch_status}")
            challenge = decode(ch_raw)
            if not isinstance(challenge, dict):
                raise PlanError("gateway machine-challenge response must be a JSON object")
            profile = challenge.get("profile")
            if profile is not None and profile != MACHINE_PROFILE:
                raise PlanError("unsupported gateway machine-challenge profile")
            nonce = challenge.get("nonce")
            if not isinstance(nonce, str) or not _NONCE_RE.fullmatch(nonce):
                raise PlanError("gateway machine-challenge returned invalid nonce")

            now = int(time.time()) if now_fn is None else int(now_fn())
            proof = make_machine_proof(
                jwk_key,
                principal=principal,
                audience=gateway_origin,
                kind="caller",
                resource=resource,
                method="POST",
                target_uri=gateway_origin + target_path,
                nonce=nonce,
                body=payload,
                now=now,
            )
            headers = {
                **machine_headers(principal, proof),
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Agent-Index-Installation-Id": installation_id,
            }

            fetch_status, fetch_raw = _do_exchange(
                gateway_origin,
                "POST",
                target_path,
                headers,
                payload,
            )
            if fetch_status == 503 and attempt < request.retry_503_attempts:
                remaining = deadline - time.monotonic()
                delay = _RETRY_503_DELAYS[min(attempt, len(_RETRY_503_DELAYS) - 1)]
                if remaining > delay:
                    sleeper(delay)
                    continue
            break

        if fetch_status != 200:
            raise PlanError(f"gateway vault token-fetch failed with HTTP {fetch_status}")
        doc = decode(fetch_raw)
        if not isinstance(doc, dict):
            raise PlanError("gateway vault token-fetch returned non-object payload")

        # Strictly validate returned contract and identity bindings against request.
        if doc.get("fetch_contract") != NORMAL_FETCH_CONTRACT:
            raise PlanError("gateway vault token-fetch response fetch_contract mismatch")
        if doc.get("acquisition") != "normal-fetch":
            raise PlanError("gateway vault token-fetch response acquisition mismatch")
        if doc.get("account") != account or doc.get("host") != host:
            raise PlanError("gateway vault token-fetch response account/host mismatch")
        if use_gateway_binding:
            if doc.get("state") != "fetched" or doc.get("binding") != binding_name:
                raise PlanError("gateway vault token-fetch response state/binding mismatch")
        else:
            if (
                doc.get("source") != source_name
                or doc.get("recipient") != recipient
                or doc.get("action") != request.action
                or doc.get("installationId") != installation_id
            ):
                raise PlanError("gateway vault token-fetch response source/recipient/action mismatch")
        if request.action == "get-azure-token":
            if doc.get("resource") != expected_azure_resource:
                raise PlanError("gateway vault token-fetch Azure resource mismatch")
            if doc.get("tenant") != expected_azure_tenant:
                raise PlanError("gateway vault token-fetch Azure tenant mismatch")

        token = doc.get("token")
        if not isinstance(token, str) or not 0 < len(token) <= 16384 or any(
            not 33 <= ord(ch) < 127 for ch in token
        ):
            raise PlanError("gateway vault token-fetch response missing valid token")

        now_after = int(time.time()) if now_fn is None else int(now_fn())
        raw_exp = doc.get("token_expires_at") if "token_expires_at" in doc else doc.get("expires_at")
        if request.action == "get-azure-token":
            if type(raw_exp) is not int or not (now_after < raw_exp < 10**12):
                raise PlanError("gateway vault token-fetch returned missing or expired Azure expiry")
            expires_at = raw_exp
        elif raw_exp is None:
            if request.allow_unattested_ttl_seconds is None:
                raise PlanError(
                    "gateway vault token-fetch returned no expiry "
                    "(pass --allow-unattested-ttl-seconds to opt into bounded fallback)"
                )
            expires_at = now_after + request.allow_unattested_ttl_seconds
        else:
            if type(raw_exp) is not int or not (now_after < raw_exp < 10**12):
                raise PlanError("gateway vault token-fetch returned invalid or expired token expiry")
            expires_at = raw_exp

        return {
            "schema": FORGE_CREDENTIAL_SCHEMA,
            "version": FORGE_CREDENTIAL_VERSION,
            "token": token,
            "expires_at": expires_at,
            "forge": scope_dict,
        }

    if request.cache_dir is None:
        return _fetch_live()

    dir_fd = _open_verified_cache_dir(request.cache_dir)
    try:
        key_digest = hashlib.sha256(key_raw).hexdigest()
        if use_gateway_binding:
            cap_digest: Any = {
                ctrl: hashlib.sha256(cap.encode("ascii")).hexdigest()
                for ctrl, cap in sorted(sources_map.items())
            }
        else:
            assert direct_capability is not None
            cap_digest = hashlib.sha256(direct_capability.encode("ascii")).hexdigest()
        cache_key = hashlib.sha256(
            canonical(
                {
                    "origin": gateway_origin,
                    "prefix": prefix,
                    "principal": principal,
                    "resource": resource,
                    "recipient": recipient,
                    "installation_id": installation_id,
                    "binding": binding_name,
                    "source": source_name,
                    "account": account,
                    "host": host,
                    "action": request.action,
                    "forge": scope_dict,
                    "azure_resource": expected_azure_resource,
                    "azure_tenant": expected_azure_tenant,
                    "allow_unattested_ttl_seconds": request.allow_unattested_ttl_seconds,
                    "ca_sha256": ca_digest,
                    "connect_host": request.connect_host,
                    "connect_port": request.connect_port,
                    "key_sha256": key_digest,
                    "cap_sha256": cap_digest,
                }
            )
        ).hexdigest()
        cache_name = f"{cache_key}.json"
        now_check = int(time.time()) if now_fn is None else int(now_fn())
        cached = _read_cached_credential(
            request.cache_dir, dir_fd, cache_name, expected_forge=scope_dict, now=now_check,
        )
        if cached is not None:
            return cached

        with _cache_key_lock(request.cache_dir, dir_fd, cache_key, deadline=deadline):
            now_locked = int(time.time()) if now_fn is None else int(now_fn())
            cached = _read_cached_credential(
                request.cache_dir, dir_fd, cache_name, expected_forge=scope_dict, now=now_locked,
            )
            if cached is not None:
                return cached
            cred = _fetch_live()
            minted_at = int(time.time()) if now_fn is None else int(now_fn())
            _write_cached_credential(
                request.cache_dir, dir_fd, cache_name, cred, minted_at=minted_at,
            )
            return cred
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


def format_forge_credential_json(credential: Mapping[str, Any]) -> str:
    """Serialize a validated forge credential document to compact JSON."""
    return encode(dict(credential)).decode("utf-8")


def register_vault_token_fetch_cli(commands: Any) -> None:
    """Register the ``vault-token-fetch`` CLI subcommand."""
    vtf_cmd = commands.add_parser(
        "vault-token-fetch",
        help="Acquire one short-lived forge credential via Gateway machine-key-v1 /token-fetch",
    )
    vtf_cmd.add_argument("--origin", default="https://fleet-gateway:8443")
    vtf_cmd.add_argument("--prefix", default=DEFAULT_VAULT_PREFIX)
    vtf_cmd.add_argument("--ca-file", type=Path)
    vtf_cmd.add_argument("--key-file", type=Path, required=True)
    vtf_cmd.add_argument("--principal", required=True)
    vtf_cmd.add_argument("--resource", required=True)
    vtf_cmd.add_argument("--recipient")
    vtf_cmd.add_argument("--source")
    vtf_cmd.add_argument("--account", required=True)
    vtf_cmd.add_argument("--capability-file", type=Path)
    vtf_cmd.add_argument("--binding")
    vtf_cmd.add_argument(
        "--controller-capability",
        action="append",
        help="Repeatable controller=capability_file for GatewayAccountFetch --binding mode",
    )
    vtf_cmd.add_argument("--installation-id", required=True)
    vtf_cmd.add_argument("--repository", required=True)
    vtf_cmd.add_argument("--host", default="github.com")
    vtf_cmd.add_argument("--action", default="get-github-token")
    vtf_cmd.add_argument("--provider", default="github")
    vtf_cmd.add_argument("--api-base")
    vtf_cmd.add_argument("--permission", default="observe")
    vtf_cmd.add_argument("--authentication", default="bearer")
    vtf_cmd.add_argument("--azure-resource")
    vtf_cmd.add_argument("--azure-tenant")
    vtf_cmd.add_argument("--connect-host")
    vtf_cmd.add_argument("--connect-port", type=int)
    vtf_cmd.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    vtf_cmd.add_argument("--allow-unattested-ttl-seconds", type=int)
    vtf_cmd.add_argument(
        "--cache-dir",
        type=Path,
        help=(
            "Explicit owner-private runtime/tmpfs directory for cross-invocation token reuse "
            f"(also configurable via {_CACHE_DIR_ENV})"
        ),
    )
    vtf_cmd.add_argument(
        "--no-cache",
        action="store_true",
        help="Disable consumer-side token caching and force a fresh Gateway fetch",
    )


def run_vault_token_fetch_cli(args: argparse.Namespace) -> int:
    """Execute ``vault-token-fetch`` from parsed CLI args and emit JSON to a captured pipe."""
    try:
        if sys.stdout.isatty():
            raise PlanError("captured-output-required")
        ctrl_caps: dict[str, Path] | None = None
        if args.controller_capability:
            ctrl_caps = {}
            for entry in args.controller_capability:
                ctrl, sep, raw_p = entry.partition("=")
                if not sep or not ctrl or not raw_p:
                    raise PlanError("--controller-capability must use controller=path")
                ctrl_caps[ctrl] = Path(raw_p)
        resolved_cache_dir: Path | None = (
            None
            if getattr(args, "no_cache", False)
            else (args.cache_dir if args.cache_dir is not None else _configured_cache_dir())
        )
        cred = fetch_vault_forge_credential(
            VaultTokenFetchRequest(
                origin=args.origin,
                prefix=args.prefix,
                ca_file=args.ca_file,
                key_file=args.key_file,
                principal=args.principal,
                resource=args.resource,
                recipient=args.recipient,
                source=args.source,
                account=args.account,
                capability_file=args.capability_file,
                binding=args.binding,
                controller_capabilities=ctrl_caps,
                installation_id=args.installation_id,
                repository=args.repository,
                host=args.host,
                action=args.action,
                provider=args.provider,
                api_base=args.api_base,
                permission=args.permission,
                authentication=args.authentication,
                azure_resource=args.azure_resource,
                azure_tenant=args.azure_tenant,
                connect_host=args.connect_host,
                connect_port=args.connect_port,
                timeout=args.timeout,
                allow_unattested_ttl_seconds=args.allow_unattested_ttl_seconds,
                cache_dir=resolved_cache_dir,
            )
        )
        print(format_forge_credential_json(cred))
    except PlanError as exc:
        print(f"fleet-manager: {exc}", file=sys.stderr)
        return 1
    return 0
