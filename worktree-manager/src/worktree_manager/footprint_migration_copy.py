"""File primitives for the footprint migration: private writes and state copies.

Every file the migration writes is created owner-only first; copied state then
takes its source file's mode (POSIX), so credentials stay private in both
directions. A destination path that passes through a symlink or junction is
refused, never followed. SQLite files are copied through the online backup API,
and a destination's leftover ``-wal``/``-shm``/``-journal`` is moved aside
before the copy replaces it, so stale frames never replay over the new file.
On POSIX, a copy returns only after its file, its name and every directory created
for it are flushed to disk, so a later selector switch never outruns the state.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any

SQLITE_HEADER = b"SQLite format 3\0"
SQLITE_SIDECARS = ("-wal", "-shm", "-journal")
_BINARY = getattr(os, "O_BINARY", 0)
_POSIX = os.name != "nt"
_WINDOWS_TRANSIENT_REPLACE_ERRORS = frozenset({5, 32})


def indirect(path: Path) -> bool:
    """Whether ``path`` itself is a symlink or a junction (any reparse point)."""
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def classify(path: Path) -> str:
    """``missing``, ``indirect``, ``directory`` or ``other``, never following a link."""
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        return "indirect"
    return "directory" if stat.S_ISDIR(info.st_mode) else "other"


def first_indirect(base: Path, path: Path) -> Path | None:
    """The first symlink or junction strictly below ``base`` on the way to ``path``."""
    start = Path(os.path.abspath(base))
    rel = Path(os.path.relpath(os.path.abspath(path), start))
    if rel.parts and rel.parts[0] == os.pardir:
        raise ValueError(f"{path} is not below {base}")
    current = start
    for part in rel.parts:
        if part == os.curdir:
            continue
        current = current / part
        if indirect(current):
            return current
    return None


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def kind_of(path: Path) -> str:
    with path.open("rb") as stream:
        return "sqlite" if stream.read(len(SQLITE_HEADER)) == SQLITE_HEADER else "file"


def _private(path: Path) -> int:
    return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _BINARY, 0o600)


def _sync_directory(directory: Path) -> None:
    if _POSIX:
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _create_directories(directory: Path) -> list[Path]:
    """Create ``directory`` and any missing parents; return those it created."""
    missing: list[Path] = []
    current = directory
    while not current.exists() and current.parent != current:
        missing.append(current)
        current = current.parent
    directory.mkdir(parents=True, exist_ok=True)
    return missing


def _sync_new_entries(created: list[Path]) -> None:
    """Make each newly created directory's own entry durable in its parent."""
    for parent in dict.fromkeys(directory.parent for directory in created):
        _sync_directory(parent)


def _write_staged(path: Path, data: bytes) -> Path:
    _sync_new_entries(_create_directories(path.parent))
    staged = path.with_name(f".{path.name}.tmp-{secrets.token_hex(8)}")
    with os.fdopen(_private(staged), "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return staged


def _is_transient_windows_replace_error(
    error: PermissionError, *, platform_name: str | None = None,
) -> bool:
    if (os.name if platform_name is None else platform_name) != "nt":
        return False
    winerror: object = getattr(error, "winerror", None)
    return winerror is None or winerror in _WINDOWS_TRANSIENT_REPLACE_ERRORS


def replace_with_retry(
    source: Path,
    destination: Path,
    *,
    attempts: int = 12,
    initial_delay_s: float = 0.01,
    max_delay_s: float = 0.25,
) -> None:
    """``os.replace(source, destination)`` retrying transient Windows lock errors.

    Windows ``MoveFileExW`` briefly raises ``PermissionError`` (``WinError 5``
    ``ERROR_ACCESS_DENIED`` or ``WinError 32`` ``ERROR_SHARING_VIOLATION``) when
    antivirus scanners, indexers, or concurrent readers hold ``destination``.
    """
    total = max(1, attempts)
    last: PermissionError | None = None
    for attempt in range(total):
        try:
            os.replace(source, destination)
            return
        except PermissionError as error:
            if not _is_transient_windows_replace_error(error):
                raise
            last = error
            if attempt + 1 < total:
                time.sleep(min(max_delay_s, initial_delay_s * (2 ** min(attempt, 5))))
    assert last is not None
    raise last


def write_private(path: Path, data: bytes) -> None:
    """Atomically replace ``path`` with an owner-only file holding ``data``."""
    staged = _write_staged(path, data)
    try:
        replace_with_retry(staged, path)
        _sync_directory(path.parent)
    finally:
        staged.unlink(missing_ok=True)


def json_bytes(value: Any) -> bytes:
    return (json.dumps(value, indent=2) + "\n").encode("utf-8")


def write_json_private(path: Path, value: Any) -> None:
    write_private(path, json_bytes(value))


def create_private_exclusive(path: Path, data: bytes) -> bool:
    """Publish ``data`` at ``path`` only if nothing is there; False if something is."""
    staged = _write_staged(path, data)
    try:
        try:
            os.link(staged, path)
        except FileExistsError:
            return False
        except OSError:
            # No hard links on this filesystem: an exclusive create is still race-free.
            try:
                descriptor = _private(path)
            except FileExistsError:
                return False
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        _sync_directory(path.parent)
        return True
    finally:
        staged.unlink(missing_ok=True)


def private_directory(directory: Path) -> None:
    """Create ``directory`` (and missing parents) and make it owner-only."""
    created = _create_directories(directory)
    if _POSIX:
        os.chmod(directory, 0o700)
    _sync_new_entries(created)


def move_aside(path: Path, destination: Path) -> dict[str, Any]:
    """Move one file into an owner-only journal directory, recording its digest first."""
    record = {"path": str(path), "movedTo": str(destination), "sha256": sha256(path)}
    private_directory(destination.parent)
    shutil.move(str(path), str(destination))
    _sync_directory(destination.parent)
    _sync_directory(path.parent)
    return record


def _source_mode(source_dir: Path) -> int:
    try:
        return stat.S_IMODE(source_dir.stat().st_mode)
    except FileNotFoundError:
        return 0o700


def _make_directories(source_root: Path, target_root: Path, target: Path) -> list[Path]:
    """Create ``target`` below ``target_root``, mirroring the source directory modes.

    An existing destination directory is never left more open to group or other
    users than its source directory, so a private legacy root stays private.
    Returns every directory created, so their entries can be made durable.
    """
    created = _create_directories(target_root.parent)
    rel = [part for part in Path(os.path.relpath(target, target_root)).parts if part != os.curdir]
    pairs = [(source_root, target_root)]
    for part in rel:
        pairs.append((pairs[-1][0] / part, pairs[-1][1] / part))
    for source_dir, target_dir in pairs:
        if not target_dir.exists():
            target_dir.mkdir()
            created.append(target_dir)
            if _POSIX:
                os.chmod(target_dir, _source_mode(source_dir))
        elif _POSIX:
            current = stat.S_IMODE(target_dir.stat().st_mode)
            narrowed = current & (_source_mode(source_dir) | 0o700)
            if narrowed != current:
                os.chmod(target_dir, narrowed)
    return created


def copy_file(
    source: Path, target: Path, *, source_root: Path, target_root: Path, aside: Path,
    displace_target: bool = False,
) -> dict[str, Any]:
    """Copy one state file and return its kind, hashes and anything moved aside.

    ``aside`` receives the destination's SQLite sidecars (and the destination
    itself when ``displace_target``), so nothing is discarded unrecorded.
    """
    link = first_indirect(target_root.parent, target)
    if link is not None:
        raise RuntimeError(f"destination passes through a symlink or junction: {link}")
    kind = kind_of(source)
    before = sha256(source)
    created = _make_directories(source_root, target_root, target.parent)
    staged = target.with_name(f".{target.name}.{secrets.token_hex(8)}.migrating")
    descriptor = _private(staged)
    owned = True
    displaced: list[dict[str, Any]] = []
    try:
        if kind == "sqlite":
            owned = False
            os.close(descriptor)
            from ._windows_paths import sqlite_file_uri

            reader = sqlite3.connect(sqlite_file_uri(source, "mode=ro"), uri=True)
            try:
                writer = sqlite3.connect(staged)
                try:
                    reader.backup(writer)
                finally:
                    writer.close()
            finally:
                reader.close()
            with staged.open("r+b") as written:
                os.fsync(written.fileno())
        else:
            output = os.fdopen(descriptor, "wb")
            owned = False
            with output, source.open("rb") as stream:
                for block in iter(lambda: stream.read(1 << 20), b""):
                    output.write(block)
                output.flush()
                os.fsync(output.fileno())
        if sha256(source) != before:
            raise RuntimeError(f"state changed while it was copied: {source}")
        after = sha256(staged)
        # A database backup is rewritten page by page; a plain copy must be byte-identical.
        if kind != "sqlite" and after != before:
            raise RuntimeError(f"staged copy does not match its source: {source}")
        if _POSIX:
            mode = stat.S_IMODE(source.stat().st_mode)
            if target.is_file():
                # A replaced file keeps any access it had already been denied.
                mode &= stat.S_IMODE(target.stat().st_mode) | 0o700
            os.chmod(staged, mode)
        if displace_target and target.is_file():
            displaced.append(move_aside(target, aside / target.name))
        for suffix in SQLITE_SIDECARS:
            sidecar = target.with_name(target.name + suffix)
            if sidecar.is_file():
                displaced.append(move_aside(sidecar, aside / sidecar.name))
        os.replace(staged, target)
    finally:
        if owned:
            os.close(descriptor)
        staged.unlink(missing_ok=True)
    # The copy only counts once its name and every directory created for it survive
    # a power loss; the selector switch that follows relies on that.
    _sync_directory(target.parent)
    _sync_new_entries(created)
    result = {"kind": kind, "sha256Before": before, "sha256After": after}
    return {**result, "displaced": displaced} if displaced else result


def narrow_to(path: Path, references: list[Path]) -> dict[str, str] | None:
    """Remove group/other access every reference lacks from ``path``; never widen it.

    Links are the caller's to refuse: every path is followed.
    """
    if not _POSIX or not references:
        return None
    current = stat.S_IMODE(path.stat().st_mode)
    allowed = 0o700
    for reference in references:
        allowed |= stat.S_IMODE(reference.stat().st_mode)
    narrowed = current & allowed
    if narrowed == current:
        return None
    os.chmod(path, narrowed)
    return {"path": str(path), "modeBefore": oct(current), "modeAfter": oct(narrowed)}
