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
MAIN_MARKETPLACE_LOCK_NAME = ".main-marketplace.lock"
MAIN_MARKETPLACE_SCHEMA = "copilot-extensions.main-marketplace"
MAIN_MARKETPLACE_VERSION = 1

_SHA40 = re.compile(r"[0-9a-f]{40}")
_ARCHIVE_PATHS = (
    ".github/plugin/marketplace.json",
    promoted_footprint.PIPELINE_STATE_PATH,
    "plugins",
)
_WIN_REPLACE_RETRY_ERRORS = frozenset({5, 32})
_MAX_STATE_BYTES = 65536


def default_suite_root() -> Path:
    return Path.home() / ".copilot-extensions"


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


@contextlib.contextmanager
def _exclusive_lock(lock_path: Path, *, timeout: float = 30.0) -> Iterator[None]:
    _ordinary(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    locked = False
    deadline = time.monotonic() + timeout
    try:
        if sys.platform == "win32":
            import msvcrt

            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out acquiring {lock_path}") from None
                    time.sleep(0.05)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out acquiring {lock_path}") from None
                    time.sleep(0.05)
        yield
    finally:
        if locked:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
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
    if not target.is_dir() or os.path.lexists(target / ".changefiles"):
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


def _sync_tree_in_place(src: Path, dst: Path, *, deadline: float | None = None) -> None:
    """Mirror ``src`` over ``dst`` atomically per file with zero missing-directory window."""
    src_files: set[Path] = set()
    src_dirs: set[Path] = set()
    for root_str, dirs, files in os.walk(src, followlinks=False):
        rel_dir = Path(root_str).relative_to(src)
        target_dir = dst / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        for dirname in dirs:
            src_dirs.add(rel_dir / dirname)
            (target_dir / dirname).mkdir(parents=True, exist_ok=True)
        for filename in files:
            rel_file = rel_dir / filename
            src_files.add(rel_file)
            src_file = Path(root_str) / filename
            dst_file = dst / rel_file
            data = src_file.read_bytes()
            if dst_file.is_file() and not dst_file.is_symlink():
                try:
                    if dst_file.read_bytes() == data:
                        continue
                except OSError:
                    pass
            executable = os.name != "nt" and bool(src_file.stat().st_mode & 0o111)
            _write_atomic(dst_file, data, executable=executable, deadline=deadline)

    for root_str, dirs, files in os.walk(dst, topdown=False, followlinks=False):
        rel_dir = Path(root_str).relative_to(dst)
        for filename in files:
            if filename.startswith(".") and filename.endswith(".tmp"):
                continue
            rel_file = rel_dir / filename
            if rel_file not in src_files:
                try:
                    (Path(root_str) / filename).unlink(missing_ok=True)
                except OSError:
                    pass
        for dirname in dirs:
            rel_sub = rel_dir / dirname
            if rel_sub not in src_dirs:
                try:
                    shutil.rmtree(Path(root_str) / dirname, ignore_errors=True)
                except OSError:
                    pass


def sync_main_marketplace(
    resolved: ResolvedSource,
    *,
    suite_root: Path | None = None,
    deadline: float | None = None,
) -> Path:
    """Materialize or update ``<suite_root>/main-marketplace`` to ``resolved.commit``."""
    if not _SHA40.fullmatch(resolved.commit) or not _SHA40.fullmatch(resolved.tree):
        raise ValueError("main-marketplace sync requires 40-char commit and tree SHAs")
    root = default_suite_root() if suite_root is None else Path(suite_root)
    _ordinary(root)
    target = root / MAIN_MARKETPLACE_DIR_NAME
    state_path = root / MAIN_MARKETPLACE_STATE_NAME
    _ordinary(target)
    _ordinary(state_path)

    if _is_current(target, state_path, resolved.commit, resolved.tree):
        return target

    provenance = promoted_footprint.validate_promoted_commit(
        resolved.checkout, resolved.commit, deadline=deadline,
    )
    if provenance.get("kind") != "promoted-commit":
        raise promoted_footprint.PromotedFootprintError(
            f"main-marketplace requires an official promoted main commit (got {provenance.get('kind')!r})"
        )
    dev_head = provenance["pipeline_state"]["last_promotion"]["dev_head"]

    root.mkdir(parents=True, exist_ok=True)
    with _exclusive_lock(root / MAIN_MARKETPLACE_LOCK_NAME):
        if _is_current(target, state_path, resolved.commit, resolved.tree):
            return target
        staging = root / f".main-marketplace-staging-{uuid.uuid4().hex}"
        staging.mkdir(parents=True, exist_ok=False)
        try:
            archive = _git_archive(resolved.checkout, resolved.commit, deadline=deadline)
            _safe_extract_tar(archive, staging)
            if os.path.lexists(staging / ".changefiles"):
                raise promoted_footprint.PromotedFootprintError(
                    "Refusing to publish raw source tree (.changefiles present) to main-marketplace"
                )
            promoted_footprint._validate_marketplace_directory(staging, content_root=staging)
            if not os.path.lexists(target):
                staging.rename(target)
            else:
                if not target.is_dir() or target.is_symlink():
                    raise ValueError(f"main-marketplace target is not an ordinary directory: {target}")
                _sync_tree_in_place(staging, target, deadline=deadline)
            state_doc = {
                "schema": MAIN_MARKETPLACE_SCHEMA,
                "version": MAIN_MARKETPLACE_VERSION,
                "commit": resolved.commit,
                "tree": resolved.tree,
                "dev_head": dev_head,
                "path": str(target.resolve()),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            _write_atomic(
                state_path,
                (json.dumps(state_doc, indent=2, sort_keys=True) + "\n").encode("utf-8"),
                deadline=deadline,
            )
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
    return target
