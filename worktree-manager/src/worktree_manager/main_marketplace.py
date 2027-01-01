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
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from . import promoted_footprint
from ._main_marketplace_guards import (
    MirrorSyncDeferredError as MirrorSyncDeferredError,
    canonical_repo as _canonical_repo,
    check_mirror_binding as _check_mirror_binding,
    incompatible_archive_plugins as _incompatible_archive_plugins,
    inspect_bound_profiles as _inspect_bound_profiles,
    ledger_stat_token as _ledger_stat_token,
)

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


def _expected_copilot_repos(suite_root: Path, target: Path) -> set[str]:
    return _inspect_bound_profiles(suite_root, target)[2]


def needs_mirror_recovery(
    suite_root: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """True when Manager's ``main-marketplace`` is interrupted or missing while ledger-stamped."""
    root = default_suite_root() if suite_root is None else Path(suite_root)
    if has_interrupted_mirror() if suite_root is None else has_interrupted_mirror(root):
        return True
    mp = root / MAIN_MARKETPLACE_DIR_NAME
    if os.path.lexists(mp):
        return False
    environ = os.environ if env is None else env
    raw_ch = environ.get("COPILOT_HOME", "").strip()
    cand_ch = Path(raw_ch) if raw_ch else None
    if cand_ch is not None and cand_ch.is_absolute() and ".." not in cand_ch.parts:
        ch = cand_ch
    else:
        home_text = (
            (environ.get("USERPROFILE") or environ.get("HOME"))
            if sys.platform == "win32"
            else environ.get("HOME")
        )
        ch = (Path(home_text) if home_text else Path.home()) / ".copilot"
    sp = ch / "settings.json"
    from . import _installation_context, _promoted_user_settings_rollback as user_rb

    ic: Any = _installation_context
    try:
        if not sp.is_file() or not ic._snew(root) or not ic._ochain(mp) or not ic._ochain(sp):
            return False
        _pfx, doc, existed = user_rb._read_settings_bounded(sp)
        if not existed:
            return False
        mps = doc.get("extraKnownMarketplaces") if isinstance(doc, Mapping) else None
        decl = mps.get("copilot-extensions") if isinstance(mps, Mapping) else None
        src = decl.get("source") if isinstance(decl, Mapping) else None
        raw_p = src.get("path") if isinstance(src, Mapping) else None
        if (
            not isinstance(decl, Mapping)
            or set(decl) != {"source"}
            or not isinstance(src, Mapping)
            or set(src) != {"source", "path"}
            or src.get("source") not in ("directory", "local")
            or not isinstance(raw_p, str)
            or not raw_p.strip()
        ):
            return False
        dec = Path(raw_p)
        resolved_dec = ic.canonical_path(dec if dec.is_absolute() else ch / dec, must_exist=False)
        resolved_mp = ic.canonical_path(mp, must_exist=False)
        if not ic.paths_equal(resolved_dec, resolved_mp):
            return False
        return ic._logical_standing_main_source(resolved_mp, ic.canonical_path(sp), root, ch) is not None
    except (OSError, ValueError, RuntimeError, user_rb.UserSettingsRollbackError):
        return False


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


def _win_lock_op(fd: int, unlock: bool) -> bool:
    if sys.platform != "win32":
        raise OSError("Windows lock operation requires win32")
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    ov = _Overlapped(Offset=_WIN_LOCK_OFFSET, OffsetHigh=0, hEvent=None)
    if unlock:
        kernel.UnlockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Overlapped)]
        kernel.UnlockFileEx.restype = wintypes.BOOL
        return bool(kernel.UnlockFileEx(msvcrt.get_osfhandle(fd), 0, 1, 0, ctypes.byref(ov)))
    kernel.LockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Overlapped)]
    kernel.LockFileEx.restype = wintypes.BOOL
    if kernel.LockFileEx(msvcrt.get_osfhandle(fd), 0x3, 0, 1, 0, ctypes.byref(ov)):
        return True
    err = ctypes.get_last_error()
    if err in {33, 5}:
        return False
    raise ctypes.WinError(err)


def _try_exclusive_lock(fd: int) -> bool:
    """Acquire a non-blocking exclusive lock matching ``plugin_resolve.promoted_override``."""
    if sys.platform == "win32":
        return _win_lock_op(fd, unlock=False)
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
        _win_lock_op(fd, unlock=True)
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


def _same_mirror_source_repo(stored: Any, requested: str) -> bool:
    if not isinstance(stored, str) or not stored.strip():
        return False
    if stored == requested:
        return True
    c_stored, c_req = _canonical_repo(stored), _canonical_repo(requested)
    return c_stored is not None and c_req is not None and c_stored == c_req


def _is_current(
    target: Path, state_path: Path, commit: str, tree: str, *, source_repo: str | None = None,
) -> bool:
    state = _read_state(state_path)
    if state is None or state.get("commit") != commit or state.get("tree") != tree:
        return False
    if source_repo is not None and not _same_mirror_source_repo(state.get("source_repo"), source_repo):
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


def is_mirror_current(
    resolved: ResolvedSource, *, suite_root: Path | None = None,
) -> bool:
    """Return True when ``main-marketplace`` already matches ``resolved`` cleanly."""
    root = default_suite_root() if suite_root is None else Path(suite_root)
    return _is_current(
        root / MAIN_MARKETPLACE_DIR_NAME,
        root / MAIN_MARKETPLACE_STATE_NAME,
        resolved.commit,
        resolved.tree,
        source_repo=resolved.selection.repo,
    )


def _run_git(
    checkout: Path, args: list[str], *, cap: float, text: bool = False,
    deadline: float | None = None,
) -> subprocess.CompletedProcess[Any]:
    timeout = promoted_footprint._remaining(deadline, cap=cap)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    kw: dict[str, Any] = {"text": True, "encoding": "utf-8", "errors": "replace"} if text else {}
    return subprocess.run(
        [
            "git", "--no-replace-objects", "-c", "core.fsmonitor=false",
            "-c", "core.longpaths=true", "-c", f"core.hooksPath={os.devnull}",
            "-c", "gc.auto=0", "-C", str(checkout), *args,
        ],
        capture_output=True, env=env, timeout=timeout, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **kw,
    )


def _git_archive(checkout: Path, commit: str, *, deadline: float | None = None) -> bytes:
    result = _run_git(
        checkout, ["archive", "--format=tar", commit, "--", *_ARCHIVE_PATHS],
        cap=120.0, deadline=deadline,
    )
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip() or str(result.returncode)
        raise RuntimeError(f"git archive failed for main-marketplace ({commit[:12]}): {detail}")
    return bytes(result.stdout)


def _parse_tar_entries(archive_bytes: bytes) -> tuple[set[Path], dict[Path, tuple[bytes, bool]]]:
    """Validate and extract regular files and directories from a tar archive in memory."""
    dirs: set[Path] = set()
    files: dict[Path, tuple[bytes, bool]] = {}
    dir_keys: set[str] = set()
    file_keys: set[str] = set()

    def _add_dir(rel_dir: Path, raw: str) -> None:
        key = rel_dir.as_posix().casefold()
        if key in file_keys:
            raise ValueError(f"Conflicting tar member path in main-marketplace archive: {raw!r}")
        dir_keys.add(key)
        dirs.add(rel_dir)

    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:") as tf:
        for member in tf.getmembers():
            if member.pax_headers and member.type == tarfile.XGLTYPE:
                continue
            raw_name = member.name
            while raw_name.startswith("./"):
                raw_name = raw_name[2:]
            if not raw_name or raw_name == ".":
                continue
            if "\\" in raw_name or "\0" in raw_name:
                raise ValueError(f"Unsafe tar member path in main-marketplace archive: {member.name!r}")
            posix = PurePosixPath(raw_name)
            if (
                posix.is_absolute()
                or any(part in {"", ".", ".."} or ":" in part for part in posix.parts)
            ):
                raise ValueError(f"Unsafe tar member path in main-marketplace archive: {member.name!r}")
            rel = Path(*posix.parts)
            if member.isdir():
                _add_dir(rel, member.name)
                for parent in rel.parents:
                    if parent != Path("."):
                        _add_dir(parent, member.name)
            elif member.isfile():
                for parent in rel.parents:
                    if parent != Path("."):
                        _add_dir(parent, member.name)
                fkey = rel.as_posix().casefold()
                if fkey in dir_keys or fkey in file_keys:
                    raise ValueError(f"Conflicting tar member path in main-marketplace archive: {member.name!r}")
                file_keys.add(fkey)
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise ValueError(f"Unreadable tar member: {member.name!r}")
                with extracted:
                    data = extracted.read()
                files[rel] = (data, os.name != "nt" and bool(member.mode & 0o111))
            else:
                raise ValueError(
                    f"Unsupported non-regular tar member in main-marketplace archive: {member.name!r}"
                )
    return dirs, files


def _validate_marketplace_entries(
    dirs: set[Path], files: dict[Path, tuple[bytes, bool]],
) -> None:
    """Validate extracted marketplace tar entries in memory using the same rules as _validate_marketplace_directory."""
    if Path(".changefiles") in dirs or Path(".changefiles") in files or any(
        p.parts and p.parts[0] == ".changefiles" for p in (*dirs, *files)
    ):
        raise promoted_footprint.PromotedFootprintError(
            "Refusing to publish raw source tree (.changefiles present) to main-marketplace"
        )
    manifest_key = next(
        (Path(*PurePosixPath(rel).parts) for rel in promoted_footprint._MARKETPLACE_JSON_CANDIDATES
         if Path(*PurePosixPath(rel).parts) in files or Path(*PurePosixPath(rel).parts) in dirs),
        None,
    )
    if manifest_key is None:
        raise promoted_footprint.PromotedFootprintError(
            "Promoted-footprint marketplace directory is missing marketplace.json"
        )
    if manifest_key not in files:
        raise promoted_footprint.PromotedFootprintError(
            f"marketplace.json must be an ordinary regular file: {manifest_key}"
        )
    raw_manifest = files[manifest_key][0]
    if len(raw_manifest) > promoted_footprint.MAX_METADATA_BYTES:
        raise promoted_footprint.PromotedFootprintError(
            "marketplace.json exceeds its 1 MiB metadata budget"
        )
    try:
        parsed = json.loads(
            raw_manifest.decode("utf-8"),
            object_pairs_hook=promoted_footprint._unique_object_pairs,
        )
    except (UnicodeError, ValueError) as exc:
        raise promoted_footprint.PromotedFootprintError(
            f"Promoted-footprint marketplace.json is invalid JSON: {exc}"
        ) from exc
    plugins = parsed.get("plugins") if isinstance(parsed, dict) else None
    if not isinstance(plugins, list) or not plugins:
        raise promoted_footprint.PromotedFootprintError(
            "Promoted-footprint marketplace.json must declare a non-empty plugins list"
        )
    for index, entry in enumerate(plugins):
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or not entry["name"].strip():
            raise promoted_footprint.PromotedFootprintError(
                f"Promoted-footprint marketplace.json plugins[{index}] is malformed"
            )
        raw_source = entry.get("source")
        if (
            not isinstance(raw_source, str) or not raw_source or raw_source != raw_source.strip()
            or raw_source.startswith(("/", "\\")) or "\\" in raw_source or ":" in raw_source
        ):
            raise promoted_footprint.PromotedFootprintError(
                f"Promoted-footprint marketplace.json plugin {entry['name']!r} lacks a valid relative source"
            )
        source_rel = PurePosixPath(raw_source)
        parts = tuple(part for part in source_rel.parts if part != ".")
        if source_rel.is_absolute() or any(part == ".." for part in source_rel.parts) or not parts:
            raise promoted_footprint.PromotedFootprintError(
                f"Promoted-footprint marketplace.json plugin {entry['name']!r} escapes marketplace root"
            )
        plugin_rel = Path(*parts)
        if plugin_rel not in dirs:
            raise promoted_footprint.PromotedFootprintError(
                f"Promoted-footprint marketplace is missing plugin directory for {entry['name']!r}"
            )
        if not any(
            plugin_rel.joinpath(*PurePosixPath(rel).parts) in files
            for rel in promoted_footprint._PLUGIN_JSON_CANDIDATES
        ):
            raise promoted_footprint.PromotedFootprintError(
                f"Promoted-footprint marketplace plugin {entry['name']!r} is missing plugin.json"
            )


def _safe_extract_tar(archive_bytes: bytes, dest: Path) -> None:
    resolved_dest = dest.resolve()
    dirs, files = _parse_tar_entries(archive_bytes)
    for rel_dir in sorted(dirs):
        out_dir = resolved_dest / rel_dir
        if not Path(os.path.normpath(out_dir)).is_relative_to(resolved_dest):
            raise ValueError(f"Tar member escapes staging directory: {rel_dir!r}")
        out_dir.mkdir(parents=True, exist_ok=True)
    for rel_file, (data, executable) in files.items():
        out_path = resolved_dest / rel_file
        if not Path(os.path.normpath(out_path)).is_relative_to(resolved_dest):
            raise ValueError(f"Tar member escapes staging directory: {rel_file!r}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)
        if executable and os.name != "nt":
            out_path.chmod(0o755)


def _retry_win_op(op: Any, *, deadline: float | None = None) -> None:
    retry_until = time.monotonic() + 2.0
    if deadline is not None:
        retry_until = min(retry_until, deadline)
    delay = 0.005
    while True:
        try:
            op()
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


def _replace_with_retry(src: Path, dst: Path, *, deadline: float | None = None) -> None:
    _retry_win_op(lambda: os.replace(src, dst), deadline=deadline)


def _write_atomic(
    path: Path, data: bytes, *, executable: bool = False, deadline: float | None = None,
) -> None:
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
    def _do() -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    _retry_win_op(_do, deadline=deadline)


def _rmtree_with_retry(path: Path, *, deadline: float | None = None) -> None:
    if path.is_symlink():
        _unlink_with_retry(path, deadline=deadline)
        return
    def _do() -> None:
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            pass
    _retry_win_op(_do, deadline=deadline)


def _ensure_directory(path: Path, *, deadline: float | None = None) -> None:
    if os.path.lexists(path):
        if path.is_symlink() or not path.is_dir():
            _unlink_with_retry(path, deadline=deadline)
    path.mkdir(parents=True, exist_ok=True)


def _raise_walk_error(error: OSError) -> None:
    raise error


_SYNC_WORKERS = 8


def _sync_one_bytes(
    data: bytes, executable: bool, dst_file: Path, *, deadline: float | None = None,
    cancel: threading.Event | None = None,
) -> None:
    if cancel is not None and cancel.is_set():
        return
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError(f"Timed out syncing main-marketplace file: {dst_file.name}")
    try:
        dst_info = dst_file.lstat()
    except FileNotFoundError:
        dst_info = None
    if dst_info is not None:
        if stat.S_ISLNK(dst_info.st_mode):
            _unlink_with_retry(dst_file, deadline=deadline)
        elif stat.S_ISDIR(dst_info.st_mode):
            _rmtree_with_retry(dst_file, deadline=deadline)
        elif stat.S_ISREG(dst_info.st_mode) and dst_info.st_size == len(data):
            try:
                dst_executable = os.name != "nt" and bool(dst_info.st_mode & 0o111)
                if (os.name == "nt" or dst_executable == executable) and dst_file.read_bytes() == data:
                    return
            except OSError:
                pass
    if cancel is not None and cancel.is_set():
        return
    _write_atomic(dst_file, data, executable=executable, deadline=deadline)


def _sync_one_file(
    src_file: Path, dst_file: Path, *, deadline: float | None = None,
    cancel: threading.Event | None = None,
) -> None:
    if cancel is not None and cancel.is_set():
        return
    data = src_file.read_bytes()
    executable = os.name != "nt" and bool(src_file.stat().st_mode & 0o111)
    _sync_one_bytes(data, executable, dst_file, deadline=deadline, cancel=cancel)


def _run_bounded_sync(
    items: list[Any], worker: Any, *, deadline: float | None = None,
) -> None:
    if len(items) <= 1:
        for item in items:
            worker(item, None)
        return
    cancel = threading.Event()
    workers = min(_SYNC_WORKERS, len(items))
    max_in_flight = workers * 2
    pool = ThreadPoolExecutor(max_workers=workers)
    in_flight: set[Future[None]] = set()
    it = iter(items)
    try:
        while True:
            while len(in_flight) < max_in_flight:
                nxt = next(it, None)
                if nxt is None:
                    break
                in_flight.add(pool.submit(worker, nxt, cancel))
            if not in_flight:
                break
            done, in_flight = wait(in_flight, return_when=FIRST_COMPLETED)
            for fut in done:
                fut.result()
    except BaseException:
        cancel.set()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        pool.shutdown(wait=True)


def _prune_stale_target(
    dst: Path, src_dirs: set[Path], src_files: set[Path], *, deadline: float | None = None,
) -> None:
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


def _sync_tree_in_place(
    src: Path | tuple[set[Path], dict[Path, tuple[bytes, bool]]] | tuple[set[Path], dict[Path, tuple[bytes, bool]], list[Path]],
    dst: Path, *, deadline: float | None = None,
) -> None:
    """Mirror ``src`` (directory, full tar entries, or incremental diff) over ``dst``."""
    if isinstance(src, tuple):
        src_dirs, files = src[0], src[1]
        deleted = src[2] if len(src) == 3 else None
        _ensure_directory(dst, deadline=deadline)
        resolved_dst = dst.resolve()
        if deleted is not None:
            for rel_del in deleted:
                if rel_del in files or rel_del in src_dirs:
                    continue
                out_del = resolved_dst / rel_del
                if not Path(os.path.normpath(out_del)).is_relative_to(resolved_dst):
                    raise ValueError(f"Diff path escapes main-marketplace target: {rel_del!r}")
                anc = resolved_dst
                skip_del = False
                for part in rel_del.parts[:-1]:
                    anc = anc / part
                    try:
                        ai = anc.lstat()
                    except FileNotFoundError:
                        skip_del = True; break
                    if stat.S_ISLNK(ai.st_mode) or (getattr(ai, "st_file_attributes", 0) or 0) & 0x400:
                        raise ValueError(f"main-marketplace deletion traverses linked path: {anc}")
                    if not stat.S_ISDIR(ai.st_mode):
                        skip_del = True; break
                if skip_del:
                    continue
                _ordinary(out_del.parent)
                if os.path.lexists(out_del):
                    if out_del.is_dir() and not out_del.is_symlink():
                        _rmtree_with_retry(out_del, deadline=deadline)
                    else:
                        _unlink_with_retry(out_del, deadline=deadline)
                parent = out_del.parent
                while parent != resolved_dst and parent.is_relative_to(resolved_dst):
                    _ordinary(parent)
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
        for rel_dir in sorted(src_dirs, key=lambda p: len(p.parts)):
            out_dir = resolved_dst / rel_dir
            if not Path(os.path.normpath(out_dir)).is_relative_to(resolved_dst):
                raise ValueError(f"Tar member escapes main-marketplace target: {rel_dir!r}")
            _ensure_directory(out_dir, deadline=deadline)
        items: list[tuple[bytes, bool, Path]] = []
        for rel_file, (data, executable) in files.items():
            out_file = resolved_dst / rel_file
            if not Path(os.path.normpath(out_file)).is_relative_to(resolved_dst):
                raise ValueError(f"Tar member escapes main-marketplace target: {rel_file!r}")
            items.append((data, executable, out_file))
        _run_bounded_sync(
            items,
            lambda item, cancel: _sync_one_bytes(item[0], item[1], item[2], deadline=deadline, cancel=cancel),
            deadline=deadline,
        )
        if deleted is None:
            _prune_stale_target(dst, src_dirs, set(files), deadline=deadline)
        return
    src_files: set[Path] = set()
    src_dirs = set()
    pairs: list[tuple[Path, Path]] = []
    for root_str, dirs, filenames in os.walk(src, followlinks=False, onerror=_raise_walk_error):
        rel_dir = Path(root_str).relative_to(src)
        target_dir = dst / rel_dir
        _ensure_directory(target_dir, deadline=deadline)
        for dirname in dirs:
            src_dirs.add(rel_dir / dirname)
            _ensure_directory(target_dir / dirname, deadline=deadline)
        for filename in filenames:
            rel_file = rel_dir / filename
            src_files.add(rel_file)
            pairs.append((Path(root_str) / filename, dst / rel_file))
    _run_bounded_sync(
        pairs,
        lambda pair, cancel: _sync_one_file(pair[0], pair[1], deadline=deadline, cancel=cancel),
        deadline=deadline,
    )
    _prune_stale_target(dst, src_dirs, src_files, deadline=deadline)


def _git_tree(checkout: Path, commit: str, *, deadline: float | None = None) -> str:
    result = _run_git(
        checkout, ["rev-parse", "--verify", "--end-of-options", f"{commit}^{{tree}}"],
        cap=30.0, text=True, deadline=deadline,
    )
    if result.returncode:
        detail = result.stderr.strip() or str(result.returncode)
        raise RuntimeError(f"git rev-parse tree failed for main-marketplace ({commit[:12]}): {detail}")
    tree = str(result.stdout).strip()
    if not _SHA40.fullmatch(tree):
        raise ValueError(f"Unexpected tree SHA for main-marketplace ({commit[:12]}): {tree!r}")
    return tree


_MAX_INCREMENTAL_FILES = 500


def _try_incremental_diff(
    checkout: Path, target: Path, state_path: Path, commit: str, *, deadline: float | None = None,
) -> tuple[str, str, set[Path], dict[Path, tuple[bytes, bool]], list[Path]] | None:
    if (
        not target.is_dir() or target.is_symlink()
        or os.path.lexists(target / IN_PROGRESS_MARKER_NAME) or os.path.lexists(target / ".changefiles")
        or not (target / ".github/plugin/marketplace.json").is_file()
        or not (target / promoted_footprint.PIPELINE_STATE_PATH).is_file()
    ):
        return None
    prev = _read_state(state_path)
    pc, pt = (prev.get("commit"), prev.get("tree")) if prev else (None, None)
    if not isinstance(pc, str) or not _SHA40.fullmatch(pc) or not isinstance(pt, str) or not _SHA40.fullmatch(pt):
        return None
    try:
        if _git_tree(checkout, pc, deadline=deadline) != pt:
            return None
    except (RuntimeError, ValueError):
        return None
    attr_diff = _run_git(checkout, ["diff", "--name-only", "-z", pc, commit, "--", ":(glob)**/.gitattributes"], cap=30.0, deadline=deadline)
    attr_grep = _run_git(checkout, ["grep", "-q", "-E", "export-(ignore|subst)", commit, "--", ":(glob)**/.gitattributes"], cap=30.0, deadline=deadline)
    if attr_diff.returncode or bytes(attr_diff.stdout) or attr_grep.returncode != 1:
        return None
    dr = _run_git(checkout, ["diff", "--name-status", "--no-renames", "-z", pc, commit, "--", *_ARCHIVE_PATHS], cap=60.0, deadline=deadline)
    if dr.returncode:
        return None
    raw_d = bytes(dr.stdout)
    toks = raw_d[:-1].split(b"\0") if raw_d.endswith(b"\0") else (raw_d.split(b"\0") if raw_d else [])
    if len(toks) % 2:
        return None
    upd: list[str] = []
    dels: list[Path] = []
    for i in range(0, len(toks), 2):
        st, rp = toks[i].decode("utf-8", "replace"), toks[i + 1].decode("utf-8", "replace")
        px = PurePosixPath(rp)
        if st not in {"A", "M", "D", "T"} or "\\" in rp or "\0" in rp or px.is_absolute() or any(p in {"", ".", ".."} or ":" in p for p in px.parts):
            return None
        (dels.append(Path(*px.parts)) if st == "D" else upd.append(rp))
    if len(upd) > _MAX_INCREMENTAL_FILES or sum(len(p) + 3 for p in upd) > 20000:
        return None
    lr = _run_git(checkout, ["ls-tree", "-r", "--name-only", "-z", commit, "--", *_ARCHIVE_PATHS], cap=60.0, deadline=deadline)
    mr = _run_git(checkout, ["show", f"{commit}:.github/plugin/marketplace.json"], cap=30.0, deadline=deadline)
    if lr.returncode or mr.returncode:
        return None
    td: set[Path] = set()
    tf: dict[Path, tuple[bytes, bool]] = {Path(".github/plugin/marketplace.json"): (bytes(mr.stdout), False)}
    dk: set[str] = set()
    fk: set[str] = set()
    for raw in bytes(lr.stdout).split(b"\0"):
        if not raw:
            continue
        rs = raw.decode("utf-8", "replace")
        p = Path(*PurePosixPath(rs).parts)
        for par in p.parents:
            if par != Path("."):
                pk = par.as_posix().casefold()
                if pk in fk:
                    raise ValueError(f"Conflicting path in main-marketplace tree: {rs!r}")
                dk.add(pk); td.add(par)
        k = p.as_posix().casefold()
        if k in dk or k in fk:
            raise ValueError(f"Conflicting path in main-marketplace tree: {rs!r}")
        fk.add(k)
        if p.name == "plugin.json":
            tf[p] = (b"{}", False)
    _validate_marketplace_entries(td, tf)
    upd_set = set(upd)
    for mp in tf:
        if mp.as_posix() in upd_set:
            continue
        try:
            mi = (target / mp).lstat()
        except OSError:
            return None
        if not stat.S_ISREG(mi.st_mode) or (getattr(mi, "st_file_attributes", 0) or 0) & 0x400:
            return None
    if not upd:
        return pc, pt, set(), {}, dels
    try:
        ar = _run_git(checkout, ["archive", "--format=tar", commit, "--", *upd], cap=120.0, deadline=deadline)
    except OSError as exc:
        if exc.errno == errno.E2BIG or getattr(exc, "winerror", None) == 206:
            return None
        raise
    if ar.returncode:
        return None
    cd, cf = _parse_tar_entries(bytes(ar.stdout))
    if any(Path(*PurePosixPath(rp).parts) not in cf for rp in upd):
        return None
    return pc, pt, cd, cf, dels


def _sync_main_marketplace_commit(
    checkout: Path,
    commit: str,
    tree: str,
    *,
    suite_root: Path | None = None,
    deadline: float | None = None,
    lock_timeout: float = 30.0,
    source_repo: str | None = None,
) -> Path:
    if not _SHA40.fullmatch(commit) or not _SHA40.fullmatch(tree):
        raise ValueError("main-marketplace sync requires 40-char commit and tree SHAs")
    root = default_suite_root() if suite_root is None else Path(suite_root)
    _ordinary(root)
    target = root / MAIN_MARKETPLACE_DIR_NAME
    state_path = root / MAIN_MARKETPLACE_STATE_NAME
    _ordinary(target)
    _ordinary(state_path)

    if _is_current(target, state_path, commit, tree, source_repo=source_repo):
        return target

    provenance = promoted_footprint.validate_promoted_commit(
        checkout, commit, deadline=deadline,
    )
    if provenance.get("kind") != "promoted-commit":
        raise promoted_footprint.PromotedFootprintError(
            f"main-marketplace requires an official promoted main commit (got {provenance.get('kind')!r})"
        )
    dev_head = provenance["pipeline_state"]["last_promotion"]["dev_head"]

    ledger_token, has_stamped = _check_mirror_binding(root, target, source_repo, deadline=deadline)

    root.mkdir(parents=True, exist_ok=True)
    inc_plan = _try_incremental_diff(checkout, target, state_path, commit, deadline=deadline)
    if (
        has_stamped
        and inc_plan is not None
        and any(
            len(p.parts) >= 4 and p.parts[0] == "plugins" and p.parts[2:4] == ("scripts", "installation-context")
            for p in inc_plan[3]
        )
    ):
        inc_plan = None
    archive: bytes | None = None
    full_entries: tuple[set[Path], dict[Path, tuple[bytes, bool]]] | None = None
    incompat: list[str] = []
    staging: Path | None = None
    rechecked = False
    try:
        for _ in range(3):
            if inc_plan is None and full_entries is None:
                archive = _git_archive(checkout, commit, deadline=deadline)
                src_dirs, src_files = _parse_tar_entries(archive)
                _validate_marketplace_entries(src_dirs, src_files)
                full_entries = (src_dirs, src_files)
                incompat = _incompatible_archive_plugins(src_dirs, src_files)
                if has_stamped and incompat:
                    raise MirrorSyncDeferredError(
                        "Refusing to replace Copilot-bound main-marketplace with older payloads lacking standing "
                        f"main-marketplace upstream-identity support ({', '.join(incompat)}); leave the current "
                        "mirror in place or restore user settings first"
                    )
            retry_full = False
            need_recheck = False
            with _exclusive_lock(root / MAIN_MARKETPLACE_LOCK_NAME, timeout=lock_timeout, deadline=deadline):
                if _is_current(target, state_path, commit, tree, source_repo=source_repo):
                    return target
                if _ledger_stat_token(root) != ledger_token:
                    need_recheck = True
                else:
                    marker_path = target / IN_PROGRESS_MARKER_NAME
                    in_place = os.path.lexists(target)
                    if not in_place:
                        if archive is None:
                            inc_plan, retry_full = None, True
                        else:
                            staging = root / f".main-marketplace-staging-{uuid.uuid4().hex}"
                            staging.mkdir(parents=True, exist_ok=False)
                            _safe_extract_tar(archive, staging)
                            promoted_footprint._validate_marketplace_directory(staging, content_root=staging)
                            _retry_win_op(lambda: staging.rename(target), deadline=deadline)
                    else:
                        if not target.is_dir() or target.is_symlink():
                            raise ValueError(f"main-marketplace target is not an ordinary directory: {target}")
                        _ordinary(marker_path)
                        if inc_plan is not None:
                            locked_state = _read_state(state_path)
                            if (
                                os.path.lexists(marker_path) or locked_state is None
                                or locked_state.get("commit") != inc_plan[0]
                                or locked_state.get("tree") != inc_plan[1]
                            ):
                                inc_plan, retry_full = None, True
                        if not retry_full:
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
                            if inc_plan is not None:
                                _sync_tree_in_place((inc_plan[2], inc_plan[3], inc_plan[4]), target, deadline=deadline)
                            else:
                                assert full_entries is not None
                                _sync_tree_in_place(full_entries, target, deadline=deadline)
                    if not retry_full:
                        state_doc: dict[str, Any] = {
                            "schema": MAIN_MARKETPLACE_SCHEMA,
                            "version": MAIN_MARKETPLACE_VERSION,
                            "commit": commit,
                            "tree": tree,
                            "dev_head": dev_head,
                            "path": str(target.resolve()),
                            "updated_at": datetime.now(timezone.utc).isoformat(),
                        }
                        if source_repo is not None:
                            state_doc["source_repo"] = source_repo
                        _write_atomic(
                            state_path,
                            (json.dumps(state_doc, indent=2, sort_keys=True) + "\n").encode("utf-8"),
                            deadline=deadline,
                        )
                        if in_place:
                            _unlink_with_retry(marker_path, deadline=deadline)
                        return target
            if need_recheck:
                if rechecked:
                    raise MirrorSyncDeferredError(
                        "Copilot-bound rollback ledger changed concurrently during main-marketplace sync; "
                        "leaving shared mirror unchanged"
                    )
                rechecked = True
                ledger_token, has_stamped = _check_mirror_binding(
                    root, target, source_repo, deadline=deadline, incompat=incompat,
                )
                if (
                    has_stamped
                    and inc_plan is not None
                    and any(
                        len(p.parts) >= 4 and p.parts[0] == "plugins" and p.parts[2:4] == ("scripts", "installation-context")
                        for p in inc_plan[3]
                    )
                ):
                    inc_plan = None
    finally:
        if staging is not None and staging.exists():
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
        source_repo=resolved.selection.repo,
    )


def sync_main_marketplace_from_checkout(
    checkout: Path,
    commit: str,
    *,
    suite_root: Path | None = None,
    deadline: float | None = None,
    lock_timeout: float = 30.0,
    source_repo: str | None = None,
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
        source_repo=source_repo,
    )
