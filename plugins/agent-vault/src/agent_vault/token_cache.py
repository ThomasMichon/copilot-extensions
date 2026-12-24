"""Cross-process short-lived provider token cache for ``agent-vault``.

Provides bounded, encrypted/owner-private caching of short-lived minted tokens
(such as Azure CLI AAD access tokens from ``az account get-access-token``)
without requiring a KeePassXC database or unlock ceremony.

Security properties:
- Refuses symlinked directories and cache files.
- On Windows, protects serialized cache payloads with user-scoped DPAPI
  (``DpapiCacheCipher``); on POSIX, enforces ``0o700`` dir and ``0o600``
  same-UID file permissions before trusting cached contents.
- Keys entries by ``(provider, resource, profile_fingerprint)`` so switching
  accounts/subscriptions (e.g. ``az login`` / ``az account set``) invalidates
  prior entries automatically.
- Caps lifetime at ``min(token_exp - margin, now + max_ttl)`` and never logs
  raw token values.
- Coordinates concurrent callers in-process with per-key single-flight locks so
  parallel processes talking to the resident service share one mint operation.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import json
import math
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from collections.abc import Iterator
from pathlib import Path
from typing import Any, TypeGuard

from agent_procutil import no_window_kwargs

from . import config

TOKEN_CACHE_DIR_ENV = "AGENT_VAULT_TOKEN_CACHE_DIR"  # noqa: S105
TOKEN_CACHE_DISABLE_ENV = "AGENT_VAULT_DISABLE_TOKEN_CACHE"  # noqa: S105
DEFAULT_MAX_TTL_S = 900.0
DEFAULT_EXPIRY_MARGIN_S = 300.0
DEFAULT_MINT_TIMEOUT_S = 25.0
SUPPORTED_MINT_PROVIDERS: frozenset[str] = frozenset({"az"})
# Match cutover.OWNER_GATED_TRANSPORTS: only 0600 AF_UNIX is proven single-user gated.
TOKEN_CACHE_ALLOWED_TRANSPORTS: frozenset[str] = frozenset({"unix"})

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def is_token_cache_disabled() -> bool:
    """Return True when short-lived token caching is explicitly disabled."""
    raw = os.environ.get(TOKEN_CACHE_DISABLE_ENV, "").strip().lower()
    return raw in _TRUTHY


def resolve_token_cache_dir(explicit: Path | None = None) -> Path:
    """Resolve the footprint-aware directory for short-lived token cache files."""
    if explicit is not None:
        return explicit
    override = os.environ.get(TOKEN_CACHE_DIR_ENV, "").strip()
    if override:
        return Path(override)
    return config.home_dir() / "token-cache"


def azure_config_dir(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return explicit
    raw = os.environ.get("AZURE_CONFIG_DIR", "").strip()
    return Path(raw) if raw else Path.home() / ".azure"


def azure_profile_fingerprint(az_dir: Path | None = None) -> str:
    """Return a cheap mtime/size fingerprint of Azure CLI profile & MSAL cache files."""
    target = azure_config_dir(az_dir)
    parts: list[str] = [str(target)]
    for name in ("azureProfile.json", "msal_token_cache.json", "msal_token_cache.bin"):
        candidate = target / name
        try:
            st = candidate.stat()
            parts.append(f"{name}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append(f"{name}:absent")
    return "|".join(parts)


def _normalize_identifier(value: object, *, label: str, max_len: int = 512) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a non-empty string")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_len or any(ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"invalid {label}")
    return cleaned


def _default_profile_fingerprint(provider: str, *, az_dir: Path | None = None) -> str:
    if provider == "az":
        return azure_profile_fingerprint(az_dir)
    return ""


def _is_finite_number(value: object) -> TypeGuard[int | float]:
    return (
        isinstance(value, (int, float))
        and type(value) is not bool
        and math.isfinite(float(value))
    )


def _cache_key(provider: str, resource: str, profile_fp: str) -> str:
    raw = json.dumps(
        [provider, resource, profile_fp], separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def _is_unsafe_path(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if path.parent.is_symlink():
            return True
    except OSError:
        return True
    return False


def _jwt_expiry_epoch(token: str) -> float | None:
    parts = token.split(".")
    if len(parts) < 2:
        return None
    payload_b64 = parts[1]
    pad = "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode((payload_b64 + pad).encode("ascii"))
        obj = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    exp = obj.get("exp") if isinstance(obj, dict) else None
    if _is_finite_number(exp) and float(exp) > 0:
        return float(exp)
    return None


def parse_az_token_json(
    stdout: str,
    *,
    now: float,
    max_ttl_s: float = DEFAULT_MAX_TTL_S,
    expiry_margin_s: float = DEFAULT_EXPIRY_MARGIN_S,
) -> tuple[str | None, float]:
    """Parse ``az account get-access-token --output json`` -> ``(token, valid_until)``."""
    if not _is_finite_number(now):
        return None, 0.0
    try:
        data: Any = json.loads(stdout)
    except ValueError:
        return None, 0.0
    if not isinstance(data, dict):
        return None, 0.0
    token = str(data.get("accessToken") or "").strip()
    if not token:
        return None, 0.0
    candidates: list[float] = []
    raw_exp = data.get("expires_on")
    if _is_finite_number(raw_exp) and float(raw_exp) > 0:
        candidates.append(float(raw_exp))
    elif isinstance(raw_exp, str) and raw_exp.strip().isdigit():
        parsed_int = int(raw_exp.strip())
        if parsed_int > 0:
            candidates.append(float(parsed_int))
    jwt_exp = _jwt_expiry_epoch(token)
    if jwt_exp is not None:
        candidates.append(jwt_exp)
    exp_epoch = min(candidates) if candidates else (now + max_ttl_s)
    valid_until = min(exp_epoch - expiry_margin_s, now + max_ttl_s)
    if not _is_finite_number(valid_until) or valid_until <= now:
        return None, 0.0
    return token, valid_until


def _encode_payload(payload: dict[str, Any]) -> bytes:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if config.IS_WINDOWS:
        from .cache_dpapi import DpapiCacheCipher

        return DpapiCacheCipher().encrypt(raw)
    return raw


def _decode_payload(blob: bytes) -> dict[str, Any] | None:
    try:
        if config.IS_WINDOWS:
            from .cache_dpapi import DpapiCacheCipher

            raw = DpapiCacheCipher().decrypt(blob)
        else:
            raw = blob
        decoded = json.loads(raw.decode("utf-8"))
    except (OSError, RuntimeError, UnicodeDecodeError, ValueError):
        return None
    return decoded if isinstance(decoded, dict) else None


def _ensure_private_dir(base: Path) -> bool:
    if base.is_symlink():
        return False
    try:
        base.mkdir(parents=True, exist_ok=True)
        if not config.IS_WINDOWS:
            os.chmod(base, 0o700)
    except OSError:
        return False
    return not base.is_symlink()


def _verify_posix_private(path: Path) -> bool:
    if config.IS_WINDOWS:
        return True
    try:
        st = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    getuid = getattr(os, "getuid", None)
    if callable(getuid) and st.st_uid != getuid():
        return False
    return (st.st_mode & 0o077) == 0


def _atomic_write_private(path: Path, blob: bytes) -> bool:
    if _is_unsafe_path(path) or not _ensure_private_dir(path.parent):
        return False
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".tok-", suffix=".tmp", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        try:
            if not config.IS_WINDOWS:
                fchmod = getattr(os, "fchmod", None)
                if callable(fchmod):
                    fchmod(fd, 0o600)
            view = memoryview(blob)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short write while persisting token cache file")
                view = view[written:]
        finally:
            os.close(fd)
        if _is_unsafe_path(path):
            tmp_path.unlink(missing_ok=True)
            return False
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                return True
            except PermissionError:
                if not config.IS_WINDOWS or attempt == 4:
                    raise
                time.sleep(0.005)
        return False
    except OSError:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        return False


_LOCK_CONTENTION_ERRNOS = frozenset(
    code
    for code in (
        errno.EAGAIN,
        errno.EWOULDBLOCK,
        errno.EACCES,
        getattr(errno, "EDEADLK", None),
        getattr(errno, "EDEADLOCK", None),
    )
    if code is not None
)


class _InprocPathLock:
    __slots__ = ("__weakref__", "lock")

    def __init__(self) -> None:
        self.lock = threading.Lock()


_INPROC_LOCKS_GUARD = threading.Lock()
_INPROC_LOCKS: weakref.WeakValueDictionary[str, _InprocPathLock] = weakref.WeakValueDictionary()


def _inproc_lock_for(path: Path) -> _InprocPathLock:
    norm = os.path.normcase(os.path.abspath(str(path)))
    with _INPROC_LOCKS_GUARD:
        holder = _INPROC_LOCKS.get(norm)
        if holder is None:
            holder = _InprocPathLock()
            _INPROC_LOCKS[norm] = holder
        return holder


def _os_try_lock(fd: int, *, release: bool = False) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK if release else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN if release else fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextlib.contextmanager
def _exclusive_key_file_lock(lock_path: Path, *, timeout: float = 5.0) -> Iterator[None]:
    """Short cross-process + cross-thread exclusive lock on a private per-key lock file."""
    if _is_unsafe_path(lock_path) or not _ensure_private_dir(lock_path.parent):
        raise OSError(f"unsafe or unwritable token-cache lock path: {lock_path}")
    deadline = time.monotonic() + timeout
    holder = _inproc_lock_for(lock_path)
    if not holder.lock.acquire(timeout=max(0.0, timeout)):
        raise TimeoutError(f"timed out waiting for in-process token-cache lock: {lock_path}")
    fd: int | None = None
    locked = False
    try:
        if _is_unsafe_path(lock_path):
            raise OSError(f"unsafe token-cache lock path: {lock_path}")
        flags = os.O_CREAT | os.O_RDWR
        if config.IS_WINDOWS:
            flags |= getattr(os, "O_BINARY", 0)
        else:
            flags |= getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(lock_path), flags, 0o600)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"token-cache lock path is not a regular file: {lock_path}")
        if not config.IS_WINDOWS:
            getuid = getattr(os, "getuid", None)
            if callable(getuid) and st.st_uid != getuid():
                raise PermissionError(
                    f"token-cache lock file not owned by current user: {lock_path}",
                )
            if (st.st_mode & 0o077) != 0:
                fchmod = getattr(os, "fchmod", None)
                if callable(fchmod):
                    fchmod(fd, 0o600)
        while True:
            try:
                _os_try_lock(fd)
                locked = True
                break
            except OSError as exc:
                if exc.errno not in _LOCK_CONTENTION_ERRNOS:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"timed out waiting for token-cache lock: {lock_path}",
                    ) from exc
                time.sleep(min(0.01, remaining))
        yield
    finally:
        if locked and fd is not None:
            with contextlib.suppress(OSError):
                _os_try_lock(fd, release=True)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        holder.lock.release()


def _mint_az_access_token(
    resource: str,
    *,
    now: float,
    az_dir: Path | None = None,
    max_ttl_s: float = DEFAULT_MAX_TTL_S,
    expiry_margin_s: float = DEFAULT_EXPIRY_MARGIN_S,
    timeout: float = DEFAULT_MINT_TIMEOUT_S,
) -> tuple[str | None, float, str]:
    az_bin = shutil.which("az")
    if not az_bin:
        return None, 0.0, "az CLI not found on PATH"
    argv = [
        az_bin,
        "account",
        "get-access-token",
        "--resource",
        resource,
        "--output",
        "json",
    ]
    run_env: dict[str, str] | None = None
    if az_dir is not None:
        run_env = dict(os.environ)
        run_env["AZURE_CONFIG_DIR"] = str(az_dir)
    try:
        proc = subprocess.run(  # noqa: S603 - fixed az account get-access-token invocation
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
            env=run_env,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, 0.0, f"az token acquisition failed: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        msg = detail[-1][:200] if detail else f"exit code {proc.returncode}"
        return None, 0.0, f"az account get-access-token failed: {msg}"
    token, valid_until = parse_az_token_json(
        proc.stdout, now=now, max_ttl_s=max_ttl_s, expiry_margin_s=expiry_margin_s,
    )
    if not token:
        return None, 0.0, "az account get-access-token returned no usable accessToken"
    return token, valid_until, ""


class TokenCacheStore:
    """In-memory + protected on-disk cross-process short-lived token cache."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        *,
        max_ttl_s: float = DEFAULT_MAX_TTL_S,
        expiry_margin_s: float = DEFAULT_EXPIRY_MARGIN_S,
    ) -> None:
        self._cache_dir = Path(os.path.abspath(os.fspath(resolve_token_cache_dir(cache_dir))))
        self._max_ttl_s = max_ttl_s
        self._expiry_margin_s = expiry_margin_s
        self._guard = threading.Lock()
        self._mem: dict[str, tuple[str, str, str, float, int]] = {}
        self._key_locks: dict[str, threading.Lock] = {}
        self._invalidation_gen: dict[str, int] = {}

    @property
    def cache_dir(self) -> Path:
        return self._cache_dir

    def _lock_for(self, key: str) -> threading.Lock:
        with self._guard:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def _gen_for(self, key: str) -> int:
        with self._guard:
            return self._invalidation_gen.get(key, 0)

    def _entry_path(self, key: str) -> Path:
        ext = ".dpapi" if config.IS_WINDOWS else ".json"
        return self.cache_dir / f"tok-{key}{ext}"

    def _rev_path(self, key: str) -> Path:
        return self.cache_dir / f"tok-{key}.rev"

    def _lock_path(self, key: str) -> Path:
        return self.cache_dir / f"tok-{key}.lock"

    def _key_file_lock(
        self, key: str, *, timeout: float = 5.0,
    ) -> contextlib.AbstractContextManager[None]:
        return _exclusive_key_file_lock(self._lock_path(key), timeout=timeout)

    def _read_disk_rev(self, key: str) -> int:
        path = self._rev_path(key)
        if _is_unsafe_path(path) or not path.is_file() or not _verify_posix_private(path):
            return 0
        try:
            raw = path.read_text(encoding="utf-8").strip()
            val = int(raw)
            return val if val >= 0 else 0
        except (OSError, ValueError):
            return 0

    def _current_rev(self, key: str) -> int:
        disk_rev = self._read_disk_rev(key)
        with self._guard:
            return max(self._invalidation_gen.get(key, 0), disk_rev)

    def _bump_rev_locked(self, key: str) -> tuple[int, bool]:
        """Increment and persist ``.rev`` while caller holds ``_key_file_lock(key)``."""
        cur = self._current_rev(key)
        with self._guard:
            next_rev = max(cur, self._invalidation_gen.get(key, 0)) + 1
            self._invalidation_gen[key] = next_rev
            self._mem.pop(key, None)
        persisted = _atomic_write_private(self._rev_path(key), str(next_rev).encode("ascii"))
        return next_rev, persisted

    def _read_disk(
        self, provider: str, resource: str, key: str, *, now: float, expected_rev: int,
    ) -> tuple[str, float, int] | None:
        path = self._entry_path(key)
        if _is_unsafe_path(path) or not path.is_file() or not _verify_posix_private(path):
            return None
        try:
            blob = path.read_bytes()
        except OSError:
            return None
        data = _decode_payload(blob)
        if not isinstance(data, dict):
            return None
        if data.get("provider") != provider or data.get("resource") != resource:
            return None
        raw_rev = data.get("rev", 0)
        entry_rev = raw_rev if type(raw_rev) is int and raw_rev >= 0 else 0
        # Require exact match with committed .rev so uncommitted ahead-of-rev files are rejected.
        if entry_rev != expected_rev:
            return None
        token = data.get("access_token")
        valid_until = data.get("valid_until")
        if not isinstance(token, str) or not token.strip() or not _is_finite_number(valid_until):
            return None
        deadline = float(valid_until)
        if not _is_finite_number(now) or now >= deadline:
            return None
        return token.strip(), deadline, entry_rev

    def _get_with_rev(
        self,
        provider: str,
        resource: str,
        *,
        profile_fp: str | None = None,
        az_dir: Path | None = None,
        now: float | None = None,
    ) -> tuple[str, float, int] | None:
        if is_token_cache_disabled():
            return None
        prov = _normalize_identifier(provider, label="provider", max_len=64).lower()
        res = _normalize_identifier(resource, label="resource")
        fp = (
            _default_profile_fingerprint(prov, az_dir=az_dir)
            if profile_fp is None
            else profile_fp
        )
        key = _cache_key(prov, res, fp)
        cur = time.time() if now is None else now
        if not _is_finite_number(cur):
            return None
        rev_before = self._current_rev(key)
        with self._guard:
            mem_entry = self._mem.get(key)
            if mem_entry is not None:
                m_prov, m_res, m_tok, m_valid, m_rev = mem_entry
                if (
                    m_prov == prov
                    and m_res == res
                    and m_rev == rev_before
                    and _is_finite_number(m_valid)
                    and cur < m_valid
                ):
                    return m_tok, m_valid, m_rev
                self._mem.pop(key, None)
        disk_entry = self._read_disk(prov, res, key, now=cur, expected_rev=rev_before)
        if disk_entry is not None:
            if self._current_rev(key) != rev_before:
                return None
            with self._guard:
                if self._invalidation_gen.get(key, 0) > rev_before:
                    return None
                self._mem[key] = (prov, res, disk_entry[0], disk_entry[1], disk_entry[2])
            return disk_entry
        return None

    def get(
        self,
        provider: str,
        resource: str,
        *,
        profile_fp: str | None = None,
        az_dir: Path | None = None,
        now: float | None = None,
    ) -> tuple[str, float] | None:
        """Return ``(access_token, valid_until)`` from memory or protected disk, or ``None``."""
        hit = self._get_with_rev(
            provider, resource, profile_fp=profile_fp, az_dir=az_dir, now=now,
        )
        return (hit[0], hit[1]) if hit is not None else None

    def _put_with_rev(
        self,
        provider: str,
        resource: str,
        token: str,
        valid_until: float,
        *,
        profile_fp: str | None = None,
        az_dir: Path | None = None,
        now: float | None = None,
        expected_gen: int | None = None,
        require_persist: bool = False,
    ) -> tuple[float, int] | None:
        if is_token_cache_disabled():
            return None
        prov = _normalize_identifier(provider, label="provider", max_len=64).lower()
        res = _normalize_identifier(resource, label="resource")
        cleaned_tok = token.strip()
        if not cleaned_tok or not _is_finite_number(valid_until):
            return None
        cur = time.time() if now is None else now
        if not _is_finite_number(cur):
            return None
        capped = min(float(valid_until), cur + self._max_ttl_s)
        jwt_exp = _jwt_expiry_epoch(cleaned_tok)
        if jwt_exp is not None and _is_finite_number(jwt_exp):
            capped = min(capped, jwt_exp - self._expiry_margin_s)
        if not _is_finite_number(capped) or capped <= cur:
            return None
        fp = (
            _default_profile_fingerprint(prov, az_dir=az_dir)
            if profile_fp is None
            else profile_fp
        )
        key = _cache_key(prov, res, fp)
        # Serialize revision check, replacement bump, and persistence without holding self._guard.
        _ = require_persist
        try:
            with self._key_file_lock(key):
                current_rev = self._current_rev(key)
                if expected_gen is not None and current_rev != expected_gen:
                    return None
                next_rev = current_rev + 1
                payload: dict[str, Any] = {
                    "version": 1,
                    "rev": next_rev,
                    "provider": prov,
                    "resource": res,
                    "access_token": cleaned_tok,
                    "valid_until": capped,
                }
                try:
                    blob = _encode_payload(payload)
                except (OSError, RuntimeError, ValueError):
                    return None
                persisted = _atomic_write_private(self._entry_path(key), blob)
                if not persisted:
                    return None
                rev_ok = _atomic_write_private(
                    self._rev_path(key), str(next_rev).encode("ascii"),
                )
                if not rev_ok:
                    with contextlib.suppress(OSError):
                        self._entry_path(key).unlink(missing_ok=True)
                    return None
                with self._guard:
                    if self._invalidation_gen.get(key, 0) > current_rev:
                        return None
                    self._invalidation_gen[key] = next_rev
                    self._mem[key] = (prov, res, cleaned_tok, capped, next_rev)
                return capped, next_rev
        except (OSError, TimeoutError):
            return None

    def put(
        self,
        provider: str,
        resource: str,
        token: str,
        valid_until: float,
        *,
        profile_fp: str | None = None,
        az_dir: Path | None = None,
        now: float | None = None,
        expected_gen: int | None = None,
        require_persist: bool = False,
    ) -> float | None:
        """Store a short-lived token in memory and protected disk cache."""
        stored = self._put_with_rev(
            provider,
            resource,
            token,
            valid_until,
            profile_fp=profile_fp,
            az_dir=az_dir,
            now=now,
            expected_gen=expected_gen,
            require_persist=require_persist,
        )
        return stored[0] if stored is not None else None

    def invalidate_with_status(
        self,
        provider: str,
        resource: str,
        *,
        profile_fp: str | None = None,
        az_dir: Path | None = None,
    ) -> tuple[bool, str]:
        """Revoke a cached token across memory and disk; returns ``(removed, error_detail)``."""
        prov = _normalize_identifier(provider, label="provider", max_len=64).lower()
        res = _normalize_identifier(resource, label="resource")
        fp = (
            _default_profile_fingerprint(prov, az_dir=az_dir)
            if profile_fp is None
            else profile_fp
        )
        key = _cache_key(prov, res, fp)
        removed = False
        errors: list[str] = []
        rev_persisted = False
        path = self._entry_path(key)
        try:
            with self._key_file_lock(key):
                with self._guard:
                    if self._mem.pop(key, None) is not None:
                        removed = True
                _next_rev, rev_persisted = self._bump_rev_locked(key)
                if not _is_unsafe_path(path):
                    try:
                        if path.exists():
                            path.unlink(missing_ok=True)
                            removed = True
                    except OSError as exc:
                        errors.append(f"failed to delete cached token file: {exc}")
        except (OSError, TimeoutError) as exc:
            with self._guard:
                if self._mem.pop(key, None) is not None:
                    removed = True
                self._invalidation_gen[key] = self._invalidation_gen.get(key, 0) + 1
            if not _is_unsafe_path(path):
                try:
                    if path.exists():
                        path.unlink(missing_ok=True)
                        removed = True
                except OSError as del_exc:
                    errors.append(f"failed to delete cached token file: {del_exc}")
            errors.append(f"failed to acquire invalidation revision lock: {exc}")
        if not rev_persisted:
            errors.append("failed to persist invalidation revision tombstone")
        return removed, "; ".join(errors)

    def invalidate(
        self,
        provider: str,
        resource: str,
        *,
        profile_fp: str | None = None,
        az_dir: Path | None = None,
    ) -> bool:
        """Remove a cached token from both memory and protected disk storage."""
        removed, err = self.invalidate_with_status(
            provider, resource, profile_fp=profile_fp, az_dir=az_dir,
        )
        return removed and not err

    def get_or_mint(
        self,
        provider: str,
        resource: str,
        *,
        force_refresh: bool = False,
        profile_fp: str | None = None,
        az_dir: Path | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Return a cached token or mint a fresh one for supported providers (single-flight)."""
        prov = _normalize_identifier(provider, label="provider", max_len=64).lower()
        res = _normalize_identifier(resource, label="resource")
        fp_before = (
            _default_profile_fingerprint(prov, az_dir=az_dir)
            if profile_fp is None
            else profile_fp
        )
        key = _cache_key(prov, res, fp_before)
        with self._lock_for(key):
            gen_before = self._current_rev(key)
            cur = time.time() if now is None else now
            if not _is_finite_number(cur):
                return {
                    "ok": False,
                    "provider": prov,
                    "resource": res,
                    "error": "invalid non-finite current timestamp",
                }
            # Verify the live Azure profile still matches fp_before after acquiring
            # the single-flight lock (for both explicit and implicit profile calls)
            # so an account switch while waiting cannot return the previous account's token.
            if prov == "az":
                local_fp = azure_profile_fingerprint(az_dir)
                if local_fp != fp_before:
                    return {
                        "ok": False,
                        "code": "az_profile_mismatch",
                        "provider": prov,
                        "resource": res,
                        "error": "caller Azure profile differs from service environment",
                    }
            if not force_refresh:
                hit = self._get_with_rev(prov, res, profile_fp=fp_before, now=cur)
                if hit is not None:
                    return {
                        "ok": True,
                        "provider": prov,
                        "resource": res,
                        "access_token": hit[0],
                        "valid_until": hit[1],
                        "cached": True,
                        "rev": hit[2],
                        "rev_path": str(self._rev_path(key)),
                    }
            if prov != "az":
                return {
                    "ok": False,
                    "provider": prov,
                    "resource": res,
                    "error": f"cache miss for provider {prov!r} (no built-in minter)",
                }
            token, valid_until, err = _mint_az_access_token(
                res,
                now=cur,
                az_dir=az_dir,
                max_ttl_s=self._max_ttl_s,
                expiry_margin_s=self._expiry_margin_s,
            )
            if not token:
                return {
                    "ok": False,
                    "provider": prov,
                    "resource": res,
                    "error": err or "failed to mint Azure CLI access token",
                }
            effective_valid = float(valid_until) if _is_finite_number(valid_until) else 0.0
            jwt_exp = _jwt_expiry_epoch(token)
            if jwt_exp is not None:
                effective_valid = min(effective_valid, jwt_exp - self._expiry_margin_s)
            effective_valid = min(effective_valid, cur + self._max_ttl_s)
            if not _is_finite_number(effective_valid) or effective_valid <= cur:
                return {
                    "ok": False,
                    "provider": prov,
                    "resource": res,
                    "error": "minted Azure CLI access token is expired or has invalid deadline",
                }
            fp_after = (
                _default_profile_fingerprint(prov, az_dir=az_dir)
                if profile_fp is None
                else azure_profile_fingerprint(az_dir)
            )
            published_rev: int | None = None
            if fp_after == fp_before and not is_token_cache_disabled():
                stored = self._put_with_rev(
                    prov,
                    res,
                    token,
                    effective_valid,
                    profile_fp=fp_before,
                    now=cur,
                    expected_gen=gen_before,
                )
                if stored is not None:
                    effective_valid, published_rev = stored
            response: dict[str, Any] = {
                "ok": True,
                "provider": prov,
                "resource": res,
                "access_token": token,
                "valid_until": effective_valid,
                "cached": False,
            }
            if published_rev is not None:
                response["rev"] = published_rev
                response["rev_path"] = str(self._rev_path(key))
            return response


def handle_service_request(
    store: TokenCacheStore,
    request: dict[str, Any],
    *,
    transport: str | None = None,
) -> dict[str, Any]:
    """Handle one ``action == 'token-cache'`` IPC request inside ``VaultService``."""
    if transport is not None and transport not in TOKEN_CACHE_ALLOWED_TRANSPORTS:
        return {
            "ok": False,
            "error": "token_cache_requires_owner_ipc",
            "retryable": True,
        }
    op = str(request.get("op") or "get").strip().lower()
    try:
        provider = _normalize_identifier(
            request.get("provider"), label="provider", max_len=64,
        ).lower()
        resource = _normalize_identifier(request.get("resource"), label="resource")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    raw_fp = request.get("profile_fp")
    profile_fp = raw_fp if isinstance(raw_fp, str) else None
    raw_az_dir = request.get("az_config_dir")
    az_dir = Path(raw_az_dir) if isinstance(raw_az_dir, str) and raw_az_dir.strip() else None
    if op == "get":
        force_refresh = bool(request.get("refresh", False))
        return store.get_or_mint(
            provider, resource, force_refresh=force_refresh, profile_fp=profile_fp, az_dir=az_dir,
        )
    if op == "put":
        raw_tok = request.get("access_token")
        raw_ttl = request.get("ttl_seconds")
        raw_valid = request.get("valid_until")
        if not isinstance(raw_tok, str) or not raw_tok.strip():
            return {"ok": False, "error": "access_token must be a non-empty string"}
        now = time.time()
        if raw_valid is not None:
            if not _is_finite_number(raw_valid):
                return {"ok": False, "error": "valid_until must be a finite number"}
            valid_until = float(raw_valid)
        elif raw_ttl is not None:
            if not _is_finite_number(raw_ttl) or float(raw_ttl) <= 0:
                return {"ok": False, "error": "ttl_seconds must be a finite positive number"}
            valid_until = now + float(raw_ttl)
        else:
            valid_until = now + DEFAULT_MAX_TTL_S
        stored = store.put(
            provider,
            resource,
            raw_tok,
            valid_until,
            profile_fp=profile_fp,
            az_dir=az_dir,
            now=now,
        )
        if stored is None:
            return {
                "ok": False,
                "error": "token cache disabled, invalid, or token already expired",
            }
        return {"ok": True, "provider": provider, "resource": resource, "valid_until": stored}
    if op == "invalidate":
        removed, err = store.invalidate_with_status(
            provider, resource, profile_fp=profile_fp, az_dir=az_dir,
        )
        if err:
            return {
                "ok": False,
                "provider": provider,
                "resource": resource,
                "removed": removed,
                "error": err,
            }
        return {"ok": True, "provider": provider, "resource": resource, "removed": removed}
    return {"ok": False, "error": f"unsupported token-cache op {op!r}"}


__all__ = [
    "DEFAULT_EXPIRY_MARGIN_S",
    "DEFAULT_MAX_TTL_S",
    "DEFAULT_MINT_TIMEOUT_S",
    "SUPPORTED_MINT_PROVIDERS",
    "TOKEN_CACHE_DIR_ENV",
    "TOKEN_CACHE_DISABLE_ENV",
    "TokenCacheStore",
    "azure_config_dir",
    "azure_profile_fingerprint",
    "handle_service_request",
    "is_token_cache_disabled",
    "parse_az_token_json",
    "resolve_token_cache_dir",
]
