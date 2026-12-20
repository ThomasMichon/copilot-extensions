"""Owner-private cross-invocation cache for ``fleet-manager vault-token-fetch``."""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import stat
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Protocol, cast

from .gateway_contract import encode
from .planning import PlanError
from .private_state import (
    create_private_file,
    private_directory,
    validate_private_directory,
    windows_private,
)

FORGE_CREDENTIAL_SCHEMA = "fleet-manager.forge-credential"
FORGE_CREDENTIAL_VERSION = 1
CACHE_DIR_ENV = "FLEET_VAULT_TOKEN_CACHE_DIR"
_MAX_CACHE_ENTRY_BYTES = 32768
_WINERROR_ALREADY_EXISTS = 183


class _WindowsLocking(Protocol):
    LK_NBLCK: int
    LK_UNLCK: int

    def locking(self, descriptor: int, mode: int, count: int, /) -> None: ...


class _PosixLocking(Protocol):
    LOCK_EX: int
    LOCK_NB: int
    LOCK_UN: int

    def flock(self, descriptor: int, operation: int, /) -> None: ...


def configured_cache_dir() -> Path | None:
    env_dir = os.environ.get(CACHE_DIR_ENV, "").strip()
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


def open_verified_cache_dir(cache_dir: Path) -> int | None:
    """Validate an explicit private cache directory and return a POSIX dir_fd (or None on Windows)."""
    if not cache_dir.is_absolute() or ".." in cache_dir.parts:
        raise PlanError("vault token cache_dir must be a canonical absolute path")
    if cache_dir.is_symlink() or _is_reparse_point(cache_dir):
        raise PlanError("vault token cache_dir must not be a symlink or reparse point")
    if os.name == "nt":
        try:
            cache_dir.parent.mkdir(parents=True, exist_ok=True)
            try:
                private_directory(cache_dir)
            except OSError as exc:
                # Concurrent first-time creators can race on CreateDirectoryW; validate
                # the winner's directory strictly rather than failing spuriously.
                if (
                    isinstance(exc, FileExistsError)
                    or getattr(exc, "winerror", None) == _WINERROR_ALREADY_EXISTS
                ):
                    validate_private_directory(cache_dir)
                else:
                    raise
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
def cache_key_lock(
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


def read_cached_credential(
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


def write_cached_credential(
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
