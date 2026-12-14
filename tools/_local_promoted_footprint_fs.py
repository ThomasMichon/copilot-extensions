"""Filesystem, lock, reader-lease, and atomic-publication helpers for local promotion."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import errno
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import time
from typing import Any
import uuid

_TOOLS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TOOLS_DIR.parent
_VERSIONED_RUNTIME_DIR = _REPO_ROOT / "libs" / "versioned-runtime"
for _entry in (str(_TOOLS_DIR), str(_VERSIONED_RUNTIME_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import prepare_runtime_source as preparation
from source_preparation_process import procutil_module
import versioned_runtime_publication as runtime_publication

MANIFEST_NAME = "promoted-footprint.json"
MANIFEST_SCHEMA = "copilot-extensions.promoted-footprint"
MANIFEST_VERSION = 1
LOCAL_KIND = "local-promotion"
INSTALL_SOURCE_NAME = "install-source.json"
WHEELS_DIR = "wheels"
SOURCE_DIR = "source"
GENERATIONS_DIR = "generations"
OWNER_MARKER_NAME = ".local-promotion-owner.json"
OWNER_MARKER_SCHEMA = "copilot-extensions.local-promotion-owner"
IN_PROGRESS_MARKER_NAME = ".local-promotion-in-progress.json"
DEFAULT_RETAIN_SECONDS = 3600.0
WIN_LOCK_OFFSET = 1 << 30
_MARKETPLACE_TEMP_DIR_RE = re.compile(r"^\.marketplace-(?:stage|prev)-[0-9a-f]{12}$")
_MARKETPLACE_TEMP_RECEIPT_RE = re.compile(
    r"^\.marketplace-manifest\.json\.(?:prev-)?[0-9a-f]{12}\.tmp$"
)
_BACKUP_DIR_RE = re.compile(r"^(?:[0-9a-f]{12}|prior)-[0-9a-f]{12}$")


class LocalPromotionError(RuntimeError):
    """Raised when local promoted-footprint production refuses inputs or fails validation."""


def ordinary(path: Path) -> None:
    if ".." in path.parts:
        raise LocalPromotionError(f"Promoted-footprint path must not contain parent components: {path}")
    for candidate in reversed((path, *path.parents)):
        try:
            metadata = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & 0x400:
            raise LocalPromotionError(f"Promoted-footprint path must not traverse links: {candidate}")


def ordinary_tree(root: Path, *, deadline: float) -> None:
    def _on_error(error: OSError) -> None:
        raise error

    for directory, children, files in os.walk(root, followlinks=False, onerror=_on_error):
        preparation._remaining(deadline)
        for entry in (Path(directory), *(Path(directory) / name for name in (*children, *files))):
            info = entry.lstat()
            if (
                stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400
                or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
            ):
                raise LocalPromotionError(
                    f"Promoted-footprint tree contains a linked or non-ordinary entry: {entry}"
                )


def relative_member(root: Path, relative: Any, *, label: str) -> Path:
    if (
        not isinstance(relative, str)
        or not relative
        or relative != relative.strip()
        or relative.startswith(("/", "\\"))
        or "\\" in relative
        or ":" in relative
    ):
        raise LocalPromotionError(f"{label} must be a footprint-relative POSIX path: {relative!r}")
    parts = PurePosixPath(relative).parts
    if not parts or any(part in {".", ".."} for part in parts):
        raise LocalPromotionError(f"{label} must not traverse parents: {relative!r}")
    member = root / relative
    ordinary(member)
    if not member.resolve().is_relative_to(root.resolve()):
        raise LocalPromotionError(f"{label} resolves outside promoted footprint: {relative!r}")
    return member


def sha256_file(path: Path, *, deadline: float) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            preparation._remaining(deadline)
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def lock_windows_fd(fd: int, *, msvcrt_mod: Any, deadline: float) -> None:
    """Lock 1 byte past EOF on Windows without writing to the lockfile."""
    while True:
        preparation._remaining(deadline)
        os.lseek(fd, WIN_LOCK_OFFSET, os.SEEK_SET)
        try:
            msvcrt_mod.locking(fd, msvcrt_mod.LK_NBLCK, 1)
            return
        except OSError as error:
            if (
                not isinstance(error, PermissionError)
                and error.errno not in {errno.EACCES, errno.EDEADLK, errno.EAGAIN}
            ):
                raise
            time.sleep(min(0.1, preparation._remaining(deadline)))


def unlock_windows_fd(fd: int, *, msvcrt_mod: Any) -> None:
    os.lseek(fd, WIN_LOCK_OFFSET, os.SEEK_SET)
    msvcrt_mod.locking(fd, msvcrt_mod.LK_UNLCK, 1)


@contextmanager
def promotion_lock(lock_path: Path, *, deadline: float) -> Iterator[None]:
    ordinary(lock_path)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    acquired = False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise LocalPromotionError(f"Promotion lockfile is not a regular file: {lock_path}")
        if sys.platform == "win32":
            import msvcrt

            lock_windows_fd(fd, msvcrt_mod=msvcrt, deadline=deadline)
            acquired = True
        else:
            import fcntl

            while True:
                preparation._remaining(deadline)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError as error:
                    if error.errno not in {errno.EACCES, errno.EAGAIN}:
                        raise
                    time.sleep(min(0.1, preparation._remaining(deadline)))
        yield
    finally:
        if acquired:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    unlock_windows_fd(fd, msvcrt_mod=msvcrt)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _try_flock_mode(fd: int, *, exclusive: bool) -> bool:
    """Acquire a non-blocking shared or exclusive byte lock; False when contended."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        import msvcrt

        class _Overlapped(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_void_p),
                ("InternalHigh", ctypes.c_void_p),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.LockFileEx.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Overlapped),
        ]
        kernel.LockFileEx.restype = wintypes.BOOL
        overlapped = _Overlapped(Offset=WIN_LOCK_OFFSET, OffsetHigh=0, hEvent=None)
        lock_flags = 0x1 | (0x2 if exclusive else 0x0)
        handle = msvcrt.get_osfhandle(fd)
        if kernel.LockFileEx(handle, lock_flags, 0, 1, 0, ctypes.byref(overlapped)):
            return True
        last_error = ctypes.get_last_error()
        if last_error in {33, 5}:  # ERROR_LOCK_VIOLATION / ERROR_ACCESS_DENIED
            return False
        raise ctypes.WinError(last_error)
    import fcntl

    try:
        fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        return True
    except OSError as error:
        if error.errno in {errno.EACCES, errno.EAGAIN}:
            return False
        raise


def _unlock_flock_mode(fd: int) -> None:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        import msvcrt

        class _Overlapped(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_void_p),
                ("InternalHigh", ctypes.c_void_p),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.UnlockFileEx.argtypes = [
            wintypes.HANDLE, wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Overlapped),
        ]
        kernel.UnlockFileEx.restype = wintypes.BOOL
        overlapped = _Overlapped(Offset=WIN_LOCK_OFFSET, OffsetHigh=0, hEvent=None)
        kernel.UnlockFileEx(msvcrt.get_osfhandle(fd), 0, 1, 0, ctypes.byref(overlapped))
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


def _lease_path_for(output: Path, generation_name: str) -> Path:
    return output / GENERATIONS_DIR / f".{generation_name}.lease"


def footprint_rw_lock_path(output: Path) -> Path:
    """Return the sibling shared/exclusive read-write lockfile path for constant ``output``."""
    target = output.absolute()
    return target.parent / f".{target.name}.rw.lock"


def backups_root(output: Path) -> Path:
    """Return the sibling rollback-backup directory outside the live constant ``output``."""
    target = output.absolute()
    return target.parent / f".{target.name}.backups"


@contextmanager
def hold_footprint_lease(
    output: Path, *, exclusive: bool = False, deadline: float | None = None,
) -> Iterator[Path]:
    """Hold a shared reader or exclusive writer lock on a constant-target promoted footprint.

    Readers (``exclusive=False``) may hold the lock concurrently across parent and
    child processes without deadlocking. Producers acquire ``exclusive=True`` only
    during the brief mirror/restore critical section so readers never observe a
    torn mix of files across ``apps/``, ``wheels/``, ``source/``, ``marketplace/``,
    ``install-source.json``, and ``promoted-footprint.json``.
    """
    effective_deadline = time.monotonic() + 30.0 if deadline is None else deadline
    target = output.absolute()
    ordinary(target)
    lock_path = footprint_rw_lock_path(target)
    ordinary(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    acquired = False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LocalPromotionError(f"Footprint lease is not a regular file: {lock_path}")
        while True:
            preparation._remaining(effective_deadline)
            if _try_flock_mode(fd, exclusive=exclusive):
                acquired = True
                break
            time.sleep(min(0.05, preparation._remaining(effective_deadline)))
        if not exclusive and not target.is_dir():
            raise LocalPromotionError(f"Promoted footprint directory is unavailable: {target}")
        yield target
    finally:
        if acquired:
            try:
                _unlock_flock_mode(fd)
            except OSError:
                pass
        os.close(fd)


@contextmanager
def hold_generation_lease(
    output: Path, generation_dir: str, *, deadline: float | None = None,
) -> Iterator[Path]:
    """Hold a shared reader lease on ``generation_dir`` so pruning never deletes it while live."""
    effective_deadline = time.monotonic() + 30.0 if deadline is None else deadline
    target = output.absolute()
    gen_path = relative_member(target, generation_dir, label="generation_dir")
    if gen_path.parent != target / GENERATIONS_DIR:
        raise LocalPromotionError(f"generation_dir must live directly under {GENERATIONS_DIR}/: {generation_dir!r}")
    lease_path = _lease_path_for(target, gen_path.name)
    ordinary(lease_path)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lease_path, flags, 0o600)
    acquired = False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LocalPromotionError(f"Generation lease is not a regular file: {lease_path}")
        while True:
            preparation._remaining(effective_deadline)
            if _try_flock_mode(fd, exclusive=False):
                acquired = True
                break
            time.sleep(min(0.05, preparation._remaining(effective_deadline)))
        if not gen_path.is_dir():
            raise LocalPromotionError(f"Promoted generation is unavailable: {gen_path}")
        yield gen_path
    finally:
        if acquired:
            try:
                _unlock_flock_mode(fd)
            except OSError:
                pass
        os.close(fd)


@contextmanager
def _try_exclusive_lease(lease_path: Path) -> Iterator[bool]:
    ordinary(lease_path)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lease_path, flags, 0o600)
    except OSError:
        yield False
        return
    acquired = False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            yield False
            return
        acquired = _try_flock_mode(fd, exclusive=True)
        yield acquired
    finally:
        if acquired:
            try:
                _unlock_flock_mode(fd)
            except OSError:
                pass
        os.close(fd)


def _is_valid_owner_marker(path: Path) -> bool:
    if not os.path.lexists(path):
        return False
    ordinary(path)
    if not path.is_file():
        return False
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (
        isinstance(parsed, dict)
        and parsed.get("schema") == OWNER_MARKER_SCHEMA
        and parsed.get("version") == 1
    )


def write_owner_marker(output: Path) -> Path:
    marker = output / OWNER_MARKER_NAME
    if _is_valid_owner_marker(marker):
        return marker
    ordinary(marker)
    payload = (json.dumps({"schema": OWNER_MARKER_SCHEMA, "version": 1}, sort_keys=True) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(marker, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LocalPromotionError(f"Owner marker is not a regular file: {marker}")
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(payload)
            stream.flush()
    finally:
        if fd >= 0:
            os.close(fd)
    return marker


def check_trusted_directory(path: Path) -> None:
    """Verify ``path`` is user-owned and not writable by other users."""
    ordinary(path)
    try:
        procutil_module("python_cache_permissions").check(path)
    except OSError as error:
        raise LocalPromotionError(
            f"Promoted-footprint directory failed ownership/permission check ({path}): {error}"
        ) from error


def assert_safe_replace_target(output: Path) -> None:
    """Refuse to overwrite or reuse untrusted or unrelated directories."""
    if not os.path.lexists(output):
        return
    ordinary(output)
    info = output.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise LocalPromotionError(f"--output exists and is not a directory: {output}")
    check_trusted_directory(output)
    generations_root = output / GENERATIONS_DIR
    if os.path.lexists(generations_root):
        if not generations_root.is_dir() or generations_root.is_symlink():
            raise LocalPromotionError(f"Generations path is not an ordinary directory: {generations_root}")
        check_trusted_directory(generations_root)
    entries = list(output.iterdir())
    if not entries:
        return
    manifest_path = output / MANIFEST_NAME
    if not os.path.lexists(manifest_path):
        # Allow recovery only when our explicit ownership breadcrumb is present and no unrelated files exist.
        names = {entry.name for entry in entries}
        allowed_exact = {
            OWNER_MARKER_NAME,
            IN_PROGRESS_MARKER_NAME,
            GENERATIONS_DIR,
            "apps",
            WHEELS_DIR,
            SOURCE_DIR,
            INSTALL_SOURCE_NAME,
            "marketplace",
            "marketplace-manifest.json",
        }
        if (
            OWNER_MARKER_NAME in names
            and all(
                name in allowed_exact
                or _MARKETPLACE_TEMP_DIR_RE.fullmatch(name) is not None
                or _MARKETPLACE_TEMP_RECEIPT_RE.fullmatch(name) is not None
                for name in names
            )
            and _is_valid_owner_marker(output / OWNER_MARKER_NAME)
            and (
                GENERATIONS_DIR not in names
                or (
                    not (output / GENERATIONS_DIR).is_symlink()
                    and (output / GENERATIONS_DIR).is_dir()
                )
            )
        ):
            return
        raise LocalPromotionError(
            f"--output {output} is a non-empty directory without {MANIFEST_NAME}; "
            "refusing to replace an unrelated directory"
        )
    ordinary(manifest_path)
    if not manifest_path.is_file():
        raise LocalPromotionError(f"--output {MANIFEST_NAME} is not a regular file: {manifest_path}")
    try:
        parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise LocalPromotionError(
            f"--output {output} contains an unreadable {MANIFEST_NAME}; refusing to replace: {error}"
        ) from error
    if (
        not isinstance(parsed, dict)
        or parsed.get("schema") != MANIFEST_SCHEMA
        or parsed.get("kind") != LOCAL_KIND
    ):
        raise LocalPromotionError(
            f"--output {output} is not a {LOCAL_KIND} promoted footprint; refusing to replace"
        )


def rename_directory(source: Path, destination: Path, *, deadline: float | None) -> None:
    preparation._rename_prepared(source, destination, deadline=deadline)


def replace_selector(source: Path, destination: Path) -> None:
    runtime_publication.replace_selector(source, destination)


def write_selector_temp(output: Path, manifest: dict[str, Any]) -> Path:
    temp_path = output.parent / f".{output.name}.{MANIFEST_NAME}.{uuid.uuid4().hex[:12]}.tmp"
    encoded = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temp_path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return temp_path


def _retired_timestamp(marker: Path, *, now: float) -> float:
    try:
        ordinary(marker)
    except LocalPromotionError:
        return now
    if os.path.lexists(marker):
        try:
            if not stat.S_ISREG(marker.lstat().st_mode):
                return now
        except OSError:
            return now
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(marker, flags, 0o600)
    except OSError:
        return now
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return now
        raw = os.read(fd, 64)
        try:
            value = float(raw.decode("utf-8").strip())
            if math.isfinite(value):
                return value
        except (UnicodeError, ValueError):
            pass
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, f"{now:.6f}\n".encode("utf-8"))
    except OSError:
        pass
    finally:
        os.close(fd)
    return now


def _remove_entry(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            path.unlink()
        except OSError:
            pass


def prune_inactive_entries(
    output: Path, *, active_generation: str | None = None,
    retain_retired_seconds: float = DEFAULT_RETAIN_SECONDS, now: float | None = None,
) -> None:
    """Retain retired legacy generations while readers hold a lease or within the grace window."""
    current_time = time.time() if now is None else now
    generations_root = output / GENERATIONS_DIR
    if generations_root.is_dir() and not generations_root.is_symlink():
        entries = list(generations_root.iterdir())
        live_names = {entry.name for entry in entries if not entry.name.startswith(".")}
        for entry in entries:
            if active_generation is not None and entry.name == active_generation:
                continue
            if entry.name.startswith("."):
                for suffix in (".retired", ".lease"):
                    if entry.name.endswith(suffix) and entry.name != ".legacy-flat.retired":
                        owner_name = entry.name[1:-len(suffix)]
                        if owner_name not in live_names and owner_name != active_generation:
                            if suffix == ".lease":
                                with _try_exclusive_lease(entry) as free:
                                    if free:
                                        try:
                                            entry.unlink(missing_ok=True)
                                        except OSError:
                                            pass
                            else:
                                entry.unlink(missing_ok=True)
                continue
            marker = generations_root / f".{entry.name}.retired"
            if current_time - _retired_timestamp(marker, now=current_time) < retain_retired_seconds:
                continue
            lease_path = _lease_path_for(output, entry.name)
            removed = False
            with _try_exclusive_lease(lease_path) as exclusive:
                if not exclusive:
                    continue
                _remove_entry(entry)
                if not os.path.lexists(entry):
                    marker.unlink(missing_ok=True)
                    removed = True
            if removed:
                # Unlink lease after closing fd so Windows permits removal.
                try:
                    lease_path.unlink(missing_ok=True)
                except OSError:
                    pass
        if active_generation is None:
            legacy_marker = generations_root / ".legacy-flat.retired"
            if os.path.lexists(legacy_marker):
                legacy_marker.unlink(missing_ok=True)
            try:
                generations_root.rmdir()
            except OSError:
                pass
    if active_generation is not None:
        legacy_paths = [
            output / name for name in ("apps", WHEELS_DIR, SOURCE_DIR, INSTALL_SOURCE_NAME)
            if os.path.lexists(output / name)
        ]
        legacy_marker = generations_root / ".legacy-flat.retired"
        if legacy_paths:
            if current_time - _retired_timestamp(legacy_marker, now=current_time) >= retain_retired_seconds:
                for legacy in legacy_paths:
                    _remove_entry(legacy)
                if not any(os.path.lexists(p) for p in legacy_paths):
                    legacy_marker.unlink(missing_ok=True)
        elif os.path.lexists(legacy_marker):
            legacy_marker.unlink(missing_ok=True)
    # Remove only recognized producer-owned temp artifacts from an interrupted persistent-marketplace swap.
    try:
        for entry in list(output.iterdir()):
            if (
                _MARKETPLACE_TEMP_DIR_RE.fullmatch(entry.name) is not None
                or _MARKETPLACE_TEMP_RECEIPT_RE.fullmatch(entry.name) is not None
            ):
                _remove_entry(entry)
    except OSError:
        pass


def prune_backups(
    output: Path,
    *,
    retain_count: int = 2,
    retain_retired_seconds: float = DEFAULT_RETAIN_SECONDS,
    protect: tuple[Path, ...] = (),
    now: float | None = None,
) -> None:
    """Prune excess sibling rollback backups while keeping recent and protected snapshots."""
    root = backups_root(output)
    if not root.is_dir() or root.is_symlink():
        return
    current_time = time.time() if now is None else now
    protected: set[str] = set()
    for item in protect:
        try:
            protected.add(os.path.normcase(os.path.normpath(str(item.resolve()))))
        except OSError:
            continue
    candidates: list[tuple[float, Path]] = []
    for entry in list(root.iterdir()):
        if _BACKUP_DIR_RE.fullmatch(entry.name) is None:
            continue
        try:
            info = entry.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            continue
        manifest_file = entry / MANIFEST_NAME
        if not manifest_file.is_file() or manifest_file.is_symlink():
            continue
        try:
            parsed = json.loads(manifest_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            not isinstance(parsed, dict)
            or parsed.get("schema") != MANIFEST_SCHEMA
            or parsed.get("kind") != LOCAL_KIND
        ):
            continue
        candidates.append((info.st_mtime, entry))
    # Newest first so retain_count always preserves the most recent rollback targets.
    candidates.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    for index, (mtime, entry) in enumerate(candidates):
        if index < max(0, retain_count):
            continue
        if current_time - mtime < retain_retired_seconds:
            continue
        try:
            norm = os.path.normcase(os.path.normpath(str(entry.resolve())))
        except OSError:
            continue
        if norm in protected:
            continue
        _remove_entry(entry)
    try:
        root.rmdir()
    except OSError:
        pass
