"""Manager-owned local ``main`` marketplace mirror for ``selector=new`` hosts.

Materializes a clean, verified promoted ``main`` marketplace tree at
``~/.copilot-extensions/main-marketplace`` (without ``.git`` or
``.changefiles``) whenever ``worktree-manager update`` pulls ``origin/main``
forward on the new application footprint.

Because provenance is kept in sibling ``main-marketplace-state.json`` rather
than ``promoted-footprint-override.json``, subsequent ``worktree-manager
update`` runs keep fetching fresh ``origin/main`` from GitHub instead of
pinning to a local commit, while ``plugin_resolve`` and ``agent-worktrees``
automatically overlay ``.github/copilot/settings.local.json`` and refresh
plugins live from this local directory.
"""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from . import promoted_footprint

if TYPE_CHECKING:
    from .runtime_source import ResolvedSource

MAIN_MARKETPLACE_DIR_NAME = "main-marketplace"
MAIN_MARKETPLACE_STATE_NAME = "main-marketplace-state.json"
MAIN_MARKETPLACE_LOCK_NAME = ".main-marketplace.rw.lock"
IN_PROGRESS_MARKER_NAME = ".local-promotion-in-progress.json"
MAIN_MARKETPLACE_SCHEMA = "copilot-extensions.main-marketplace"
MAIN_MARKETPLACE_VERSION = 1

_SHA40 = re.compile(r"[0-9a-f]{40}")
_ARCHIVE_PATHS = (
    ".github/plugin/marketplace.json",
    promoted_footprint.PIPELINE_STATE_PATH,
    "plugins",
)
_WIN_LOCK_OFFSET = 1 << 30
_WIN_REPLACE_RETRY_ERRORS = frozenset({5, 32})
_MAX_STATE_BYTES = 65536


def default_suite_root() -> Path:
    return Path.home() / ".copilot-extensions"


def has_interrupted_mirror(suite_root: Path | None = None) -> bool:
    """Return True when the Manager-owned ``main-marketplace`` carries an in-progress marker."""
    root = default_suite_root() if suite_root is None else Path(suite_root)
    return os.path.lexists(root / MAIN_MARKETPLACE_DIR_NAME / IN_PROGRESS_MARKER_NAME)


def _ordinary(path: Path) -> None:
    if ".." in path.parts:
        raise ValueError("main-marketplace path must not contain parent traversal")
    for candidate in reversed((path, *path.parents)):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError(f"main-marketplace path must not traverse linked paths: {candidate}")


def _try_exclusive_lock(fd: int) -> bool:
    """Acquire a non-blocking exclusive lock matching ``plugin_resolve.promoted_override``."""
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
        overlapped = _Overlapped(Offset=_WIN_LOCK_OFFSET, OffsetHigh=0, hEvent=None)
        # LOCKFILE_FAIL_IMMEDIATELY (0x1) | LOCKFILE_EXCLUSIVE_LOCK (0x2)
        if kernel.LockFileEx(msvcrt.get_osfhandle(fd), 0x3, 0, 1, 0, ctypes.byref(overlapped)):
            return True
        last_error = ctypes.get_last_error()
        if last_error in {33, 5}:
            return False
        raise ctypes.WinError(last_error)
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EAGAIN}:
            return False
        raise


def _unlock_exclusive_lock(fd: int) -> None:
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
        overlapped = _Overlapped(Offset=_WIN_LOCK_OFFSET, OffsetHigh=0, hEvent=None)
        kernel.UnlockFileEx(msvcrt.get_osfhandle(fd), 0, 1, 0, ctypes.byref(overlapped))
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def _exclusive_lock(
    lock_path: Path, *, timeout: float = 30.0, deadline: float | None = None,
) -> Iterator[None]:
    _ordinary(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    locked = False
    wait_until = time.monotonic() + max(0.0, timeout)
    if deadline is not None:
        wait_until = min(wait_until, deadline)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"main-marketplace lock is not a regular file: {lock_path}")
        while True:
            if _try_exclusive_lock(fd):
                locked = True
                break
            remaining = wait_until - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out acquiring {lock_path}")
            time.sleep(min(0.05, remaining))
        yield
    finally:
        if locked:
            try:
                _unlock_exclusive_lock(fd)
            except OSError:
                pass
        os.close(fd)


def _read_state(state_path: Path) -> dict[str, Any] | None:
    try:
        info = state_path.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & 0x400
        or info.st_nlink != 1
        or info.st_size > _MAX_STATE_BYTES
    ):
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if (
        not isinstance(data, dict)
        or data.get("schema") != MAIN_MARKETPLACE_SCHEMA
        or type(data.get("version")) is not int
        or data["version"] != MAIN_MARKETPLACE_VERSION
    ):
        return None
    return data


def _is_current(target: Path, state_path: Path, commit: str, tree: str) -> bool:
    state = _read_state(state_path)
    if state is None or state.get("commit") != commit or state.get("tree") != tree:
        return False
    if (
        not target.is_dir()
        or os.path.lexists(target / ".changefiles")
        or os.path.lexists(target / IN_PROGRESS_MARKER_NAME)
    ):
        return False
    if not (target / ".github" / "plugin" / "marketplace.json").is_file():
        return False
    return (target / promoted_footprint.PIPELINE_STATE_PATH).is_file()


def _git_archive(checkout: Path, commit: str, *, deadline: float | None = None) -> bytes:
    timeout = promoted_footprint._remaining(deadline, cap=120.0)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    result = subprocess.run(
        [
            "git",
            "--no-replace-objects",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.longpaths=true",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "gc.auto=0",
            "-C",
            str(checkout),
            "archive",
            "--format=tar",
            commit,
            "--",
            *_ARCHIVE_PATHS,
        ],
        capture_output=True,
        env=env,
        timeout=timeout,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip() or str(result.returncode)
        raise RuntimeError(f"git archive failed for main-marketplace ({commit[:12]}): {detail}")
    return result.stdout


def _safe_extract_tar(archive_bytes: bytes, dest: Path) -> None:
    resolved_dest = dest.resolve()
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:") as tf:
        for member in tf.getmembers():
            if member.pax_headers and member.type == tarfile.XGLTYPE:
                continue
            raw_name = member.name
            while raw_name.startswith("./"):
                raw_name = raw_name[2:]
            if not raw_name or raw_name == ".":
                continue
            posix = PurePosixPath(raw_name)
            if posix.is_absolute() or any(part in {"", ".", ".."} for part in posix.parts):
                raise ValueError(f"Unsafe tar member path in main-marketplace archive: {member.name!r}")
            out_path = resolved_dest.joinpath(*posix.parts)
            if not out_path.resolve(strict=False).is_relative_to(resolved_dest):
                raise ValueError(f"Tar member escapes staging directory: {member.name!r}")
            if member.isdir():
                out_path.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                out_path.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise ValueError(f"Unreadable tar member: {member.name!r}")
                with extracted:
                    data = extracted.read()
                out_path.write_bytes(data)
                if os.name != "nt" and (member.mode & 0o111):
                    out_path.chmod(0o755)
            else:
                raise ValueError(
                    f"Unsupported non-regular tar member in main-marketplace archive: {member.name!r}"
                )


def _replace_with_retry(src: Path, dst: Path, *, deadline: float | None = None) -> None:
    retry_until = time.monotonic() + 2.0
    if deadline is not None:
        retry_until = min(retry_until, deadline)
    delay = 0.005
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            if (
                os.name != "nt"
                or getattr(exc, "winerror", None) not in _WIN_REPLACE_RETRY_ERRORS
                or time.monotonic() >= retry_until
            ):
                raise
            time.sleep(min(delay, max(0.0, retry_until - time.monotonic())))
            delay = min(delay * 2.0, 0.05)


def _write_atomic(path: Path, data: bytes, *, executable: bool = False, deadline: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if executable and os.name != "nt":
            tmp_path.chmod(0o755)
        _replace_with_retry(tmp_path, path, deadline=deadline)
    finally:
        tmp_path.unlink(missing_ok=True)


def _unlink_with_retry(path: Path, *, deadline: float | None = None) -> None:
    retry_until = time.monotonic() + 2.0
    if deadline is not None:
        retry_until = min(retry_until, deadline)
    delay = 0.005
    while True:
        try:
            path.unlink()
            return
        except FileNotFoundError:
            return
        except PermissionError as exc:
            if (
                os.name != "nt"
                or getattr(exc, "winerror", None) not in _WIN_REPLACE_RETRY_ERRORS
                or time.monotonic() >= retry_until
            ):
                raise
            time.sleep(min(delay, max(0.0, retry_until - time.monotonic())))
            delay = min(delay * 2.0, 0.05)


def _rmtree_with_retry(path: Path, *, deadline: float | None = None) -> None:
    if path.is_symlink():
        _unlink_with_retry(path, deadline=deadline)
        return
    retry_until = time.monotonic() + 2.0
    if deadline is not None:
        retry_until = min(retry_until, deadline)
    delay = 0.005
    while True:
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except PermissionError as exc:
            if (
                os.name != "nt"
                or getattr(exc, "winerror", None) not in _WIN_REPLACE_RETRY_ERRORS
                or time.monotonic() >= retry_until
            ):
                raise
            time.sleep(min(delay, max(0.0, retry_until - time.monotonic())))
            delay = min(delay * 2.0, 0.05)


def _ensure_directory(path: Path, *, deadline: float | None = None) -> None:
    if os.path.lexists(path):
        if path.is_symlink() or not path.is_dir():
            _unlink_with_retry(path, deadline=deadline)
    path.mkdir(parents=True, exist_ok=True)


def _raise_walk_error(error: OSError) -> None:
    raise error


def _sync_tree_in_place(src: Path, dst: Path, *, deadline: float | None = None) -> None:
    """Mirror ``src`` over ``dst`` atomically per file with zero missing-directory window."""
    src_files: set[Path] = set()
    src_dirs: set[Path] = set()
    for root_str, dirs, files in os.walk(src, followlinks=False, onerror=_raise_walk_error):
        rel_dir = Path(root_str).relative_to(src)
        target_dir = dst / rel_dir
        _ensure_directory(target_dir, deadline=deadline)
        for dirname in dirs:
            src_dirs.add(rel_dir / dirname)
            _ensure_directory(target_dir / dirname, deadline=deadline)
        for filename in files:
            rel_file = rel_dir / filename
            src_files.add(rel_file)
            src_file = Path(root_str) / filename
            dst_file = dst / rel_file
            data = src_file.read_bytes()
            executable = os.name != "nt" and bool(src_file.stat().st_mode & 0o111)
            if os.path.lexists(dst_file):
                if dst_file.is_symlink():
                    _unlink_with_retry(dst_file, deadline=deadline)
                elif dst_file.is_dir():
                    _rmtree_with_retry(dst_file, deadline=deadline)
                elif dst_file.is_file():
                    try:
                        dst_executable = os.name != "nt" and bool(dst_file.stat().st_mode & 0o111)
                        if dst_file.read_bytes() == data and (os.name == "nt" or dst_executable == executable):
                            continue
                    except OSError:
                        pass
            _write_atomic(dst_file, data, executable=executable, deadline=deadline)

    for root_str, dirs, files in os.walk(dst, topdown=False, followlinks=False, onerror=_raise_walk_error):
        rel_dir = Path(root_str).relative_to(dst)
        for filename in files:
            if filename.startswith(".") and filename.endswith(".tmp"):
                continue
            if rel_dir == Path(".") and filename == IN_PROGRESS_MARKER_NAME:
                continue
            rel_file = rel_dir / filename
            if rel_file not in src_files:
                _unlink_with_retry(Path(root_str) / filename, deadline=deadline)
        for dirname in dirs:
            rel_sub = rel_dir / dirname
            if rel_sub not in src_dirs:
                _rmtree_with_retry(Path(root_str) / dirname, deadline=deadline)


def _git_tree(checkout: Path, commit: str, *, deadline: float | None = None) -> str:
    timeout = promoted_footprint._remaining(deadline, cap=30.0)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    result = subprocess.run(
        [
            "git",
            "--no-replace-objects",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.longpaths=true",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "gc.auto=0",
            "-C",
            str(checkout),
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{commit}^{{tree}}",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        detail = result.stderr.strip() or str(result.returncode)
        raise RuntimeError(f"git rev-parse tree failed for main-marketplace ({commit[:12]}): {detail}")
    tree = result.stdout.strip()
    if not _SHA40.fullmatch(tree):
        raise ValueError(f"Unexpected tree SHA for main-marketplace ({commit[:12]}): {tree!r}")
    return tree


def _sync_main_marketplace_commit(
    checkout: Path,
    commit: str,
    tree: str,
    *,
    suite_root: Path | None = None,
    deadline: float | None = None,
    lock_timeout: float = 30.0,
) -> Path:
    if not _SHA40.fullmatch(commit) or not _SHA40.fullmatch(tree):
        raise ValueError("main-marketplace sync requires 40-char commit and tree SHAs")
    root = default_suite_root() if suite_root is None else Path(suite_root)
    _ordinary(root)
    target = root / MAIN_MARKETPLACE_DIR_NAME
    state_path = root / MAIN_MARKETPLACE_STATE_NAME
    _ordinary(target)
    _ordinary(state_path)

    if _is_current(target, state_path, commit, tree):
        return target

    provenance = promoted_footprint.validate_promoted_commit(
        checkout, commit, deadline=deadline,
    )
    if provenance.get("kind") != "promoted-commit":
        raise promoted_footprint.PromotedFootprintError(
            f"main-marketplace requires an official promoted main commit (got {provenance.get('kind')!r})"
        )
    dev_head = provenance["pipeline_state"]["last_promotion"]["dev_head"]

    root.mkdir(parents=True, exist_ok=True)
    staging = root / f".main-marketplace-staging-{uuid.uuid4().hex}"
    staging.mkdir(parents=True, exist_ok=False)
    try:
        archive = _git_archive(checkout, commit, deadline=deadline)
        _safe_extract_tar(archive, staging)
        if os.path.lexists(staging / ".changefiles"):
            raise promoted_footprint.PromotedFootprintError(
                "Refusing to publish raw source tree (.changefiles present) to main-marketplace"
            )
        promoted_footprint._validate_marketplace_directory(staging, content_root=staging)
        with _exclusive_lock(root / MAIN_MARKETPLACE_LOCK_NAME, timeout=lock_timeout, deadline=deadline):
            if _is_current(target, state_path, commit, tree):
                return target
            marker_path = target / IN_PROGRESS_MARKER_NAME
            in_place = os.path.lexists(target)
            if not in_place:
                staging.rename(target)
            else:
                if not target.is_dir() or target.is_symlink():
                    raise ValueError(f"main-marketplace target is not an ordinary directory: {target}")
                _ordinary(marker_path)
                if os.path.lexists(marker_path) and marker_path.is_dir():
                    _rmtree_with_retry(marker_path, deadline=deadline)
                marker_doc = {
                    "schema": MAIN_MARKETPLACE_SCHEMA,
                    "version": MAIN_MARKETPLACE_VERSION,
                    "commit": commit,
                    "tree": tree,
                    "started_at": datetime.now(timezone.utc).isoformat(),
                }
                _write_atomic(
                    marker_path,
                    (json.dumps(marker_doc, indent=2, sort_keys=True) + "\n").encode("utf-8"),
                    deadline=deadline,
                )
                _sync_tree_in_place(staging, target, deadline=deadline)
            state_doc = {
                "schema": MAIN_MARKETPLACE_SCHEMA,
                "version": MAIN_MARKETPLACE_VERSION,
                "commit": commit,
                "tree": tree,
                "dev_head": dev_head,
                "path": str(target.resolve()),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            _write_atomic(
                state_path,
                (json.dumps(state_doc, indent=2, sort_keys=True) + "\n").encode("utf-8"),
                deadline=deadline,
            )
            if in_place:
                _unlink_with_retry(marker_path, deadline=deadline)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    return target


def sync_main_marketplace(
    resolved: ResolvedSource,
    *,
    suite_root: Path | None = None,
    deadline: float | None = None,
    lock_timeout: float = 30.0,
) -> Path:
    """Materialize or update ``<suite_root>/main-marketplace`` to ``resolved.commit``."""
    return _sync_main_marketplace_commit(
        resolved.checkout,
        resolved.commit,
        resolved.tree,
        suite_root=suite_root,
        deadline=deadline,
        lock_timeout=lock_timeout,
    )


def sync_main_marketplace_from_checkout(
    checkout: Path,
    commit: str,
    *,
    suite_root: Path | None = None,
    deadline: float | None = None,
    lock_timeout: float = 30.0,
) -> Path:
    """Materialize or update ``<suite_root>/main-marketplace`` directly from a promoted checkout commit."""
    if not _SHA40.fullmatch(commit):
        raise ValueError("main-marketplace sync requires a 40-char commit SHA")
    tree = _git_tree(checkout, commit, deadline=deadline)
    return _sync_main_marketplace_commit(
        checkout,
        commit,
        tree,
        suite_root=suite_root,
        deadline=deadline,
        lock_timeout=lock_timeout,
    )
