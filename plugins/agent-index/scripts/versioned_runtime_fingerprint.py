"""Canonical source fingerprint framing and filesystem inventory, without runtime activation."""
from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, MutableMapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
import os
from os import PathLike
from pathlib import Path
import stat
from types import ModuleType
from typing import cast


def normalize_windows_extended_path(target: str) -> str:
    """Normalize extended drive and UNC prefixes, preserving ordinary target names."""
    unc_prefix = "\\\\?\\UNC\\"
    if target[:len(unc_prefix)].casefold() == unc_prefix.casefold():
        return "\\\\" + target[len(unc_prefix):]
    if target.startswith("\\\\?\\"):
        return target[4:]
    return target



def native_path(path: Path) -> Path:
    if os.name != "nt":
        return Path(path)
    value = os.path.abspath(path)
    if not value.startswith("\\\\?\\"):
        value = "\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value
    return Path(value)



def fingerprint_entries(
    entries: Mapping[Path, str], *, label: Callable[[Path], str],
    root_label: Callable[[Path], str], roots: Collection[Path],
    normalize_link: Callable[[str], str], path_type: Callable[[str], Path],
    file_hashes: MutableMapping[Path, str] | None, on_file: Callable[[Path, bytes], None] | None,
    on_progress: Callable[[], None] | None = None,
    io_path: Callable[[Path], Path] = lambda path: path,
    reported_path: Callable[[Path], Path] = lambda path: path,
    _os_module: ModuleType = os,
    parallel_reads: bool = False,
) -> str:
    """Hash validated entries with the unchanged ordered, length-framed format."""
    import hashlib
    os = _os_module

    def frame(data: bytes) -> bytes:
        return len(data).to_bytes(8, "big") + data

    labels = {entry: label(entry) for entry in entries}
    ordered = sorted(entries, key=labels.__getitem__)
    parallel = (on_file is None or parallel_reads) and len(ordered) > 1
    workers, window = (8, 16) if len(ordered) > 32 else (4, 4)
    digest = hashlib.sha256()
    with ThreadPoolExecutor(max_workers=workers) if parallel else nullcontext() as readers:
        def submit(entry: Path) -> Future[bytes] | None:
            return (cast(ThreadPoolExecutor, readers).submit(io_path(entry).read_bytes)
                    if entries[entry] != "symlink" else None)

        pending = {entry: submit(entry) for entry in ordered[:window]} if readers is not None else {}
        for index, entry in enumerate(ordered):
            kind = entries[entry]
            future = pending.pop(entry, None)
            if kind == "symlink":
                try:
                    target = normalize_link(os.readlink(io_path(entry)))
                except OSError as exc:
                    raise OSError(f"fingerprint_source: could not read symlink {entry}: {exc}") from exc
                if os.path.isabs(target):
                    try:
                        resolved = path_type(normalize_link(str(
                            io_path(path_type(target)).resolve(),
                        )))
                    except OSError:
                        resolved = None
                    if resolved is not None and any(
                        resolved == root or resolved.is_relative_to(root) for root in roots
                    ):
                        target = root_label(resolved)
                data = path_type(target).as_posix().encode("utf-8")
            else:
                try:
                    data = future.result() if future is not None else io_path(entry).read_bytes()
                except OSError as exc:
                    raise OSError(f"fingerprint_source: could not read {entry}: {exc}") from exc
                if file_hashes is not None or on_file is not None:
                    observed = reported_path(entry)
                    if file_hashes is not None:
                        file_hashes[observed] = hashlib.sha256(data).hexdigest()
                    if on_file is not None:
                        on_file(observed, data)
            digest.update(frame(labels[entry].encode("utf-8")))
            digest.update(frame(kind.encode("utf-8")))
            digest.update(frame(data))
            if on_progress is not None:
                on_progress()
            if readers is not None and index + window < len(ordered):
                next_entry = ordered[index + window]
                pending[next_entry] = submit(next_entry)
    return digest.hexdigest()



def fingerprint_source(
    paths: Iterable[str | os.PathLike[str]], *,
    _normalize_windows_extended_path: Callable[[str], str] = normalize_windows_extended_path,
    _native_path: Callable[[Path], Path] = native_path,
    _fingerprint_entries: Callable[..., str] = fingerprint_entries,
    on_progress: Callable[[], None] | None = None,
    file_hashes: MutableMapping[Path, str] | None = None,
    on_file: Callable[[Path, bytes], None] | None = None,
    _os_module: ModuleType = os,
    parallel_reads: bool = False,
) -> str:
    """Return a stable sha256 fingerprint over a frozen set of source paths.

    Walks directories recursively with 8-byte big-endian length framing over
    label, entry kind, and bytes in label order. Labels are relative to the
    most specific declared root, prefixed by that root's path relative to all
    roots' common ancestor, preserving relocation invariance. Fails closed on
    missing roots, unreadable files/directories, declared symlink roots,
    unsupported entry types, or nested symlinks whose resolved target escapes
    all declared roots (dangling nested symlinks remain identity-only).
    """
    import os as _os
    os = _os_module

    if file_hashes:
        raise ValueError("fingerprint_source file_hashes collector must be empty")

    def _lstat_mode(p: Path, context: str) -> int:
        try:
            return _os.lstat(_native_path(p)).st_mode
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise OSError(f"fingerprint_source: could not stat {p} ({context})") from exc

    resolved_parents: dict[Path, Path] = {}
    reported_roots: dict[Path, Path] = {}

    def _declared_root_path(p: str | PathLike[str]) -> Path:
        value = os.fspath(p)
        raw = Path(_normalize_windows_extended_path(value) if os.name == "nt" else value)
        if not raw.is_absolute():
            raw = Path.cwd() / raw
        parent = raw.parent
        if parent not in resolved_parents:
            resolved_parents[parent] = Path(_normalize_windows_extended_path(str(
                _native_path(parent).resolve(),
            )))
        root = resolved_parents[parent] / raw.name
        if os.name == "nt" and raw.name == "..":
            root = resolved_parents[parent].parent
        spelling = _native_path(root) if os.name == "nt" and value.startswith("\\\\?\\") else root
        reported_roots.setdefault(root, spelling)
        return root

    roots = [_declared_root_path(p) for p in paths]
    root_modes: dict[Path, int] = {}
    for root_path in roots:
        try:
            root_modes[root_path] = _lstat_mode(root_path, "declared root")
        except FileNotFoundError:
            raise FileNotFoundError(
                f"fingerprint_source: declared input path does not exist: {root_path}"
            )
    ordered_roots = sorted(roots, key=lambda r: len(r.parts), reverse=True)
    common_root = Path(_os.path.commonpath([str(r) for r in roots]))

    def _root_label(root_path: Path) -> str:
        if root_path == common_root:
            return "."
        return root_path.relative_to(common_root).as_posix()

    def _require_target_within_declared_roots(candidate: Path) -> None:
        try:
            target_resolved = Path(_normalize_windows_extended_path(str(
                _native_path(candidate).resolve(strict=True),
            )))
        except FileNotFoundError:
            return
        except OSError as exc:
            raise OSError(
                f"fingerprint_source: could not resolve symlink target "
                f"for {candidate}: {exc}"
            ) from exc
        if any(
            target_resolved == r or target_resolved.is_relative_to(r)
            for r in roots
        ):
            return
        raise ValueError(
            f"fingerprint_source: symlink {candidate} points outside "
            f"every declared root (to {target_resolved}) -- its content "
            f"is not otherwise covered by this fingerprint; declare the "
            f"target directly as an additional root, or avoid this "
            f"undeclared external symlink"
        )

    def _unsupported(path: Path, *, declared: bool = False) -> ValueError:
        loc = f"declared root {path}" if declared else str(path)
        return ValueError(
            f"fingerprint_source: unsupported filesystem object type at {loc} "
            f"(not a regular file, directory, or symlink)"
        )

    entries: dict[Path, str] = {}
    for root_path in roots:
        mode = root_modes[root_path]
        if stat.S_ISLNK(mode):
            raise ValueError(
                f"fingerprint_source: declared root is a symlink, not a "
                f"resolved content path: {root_path} -> "
                f"{_os.readlink(_native_path(root_path))!r} -- declare the real target "
                f"path so its actual content is covered"
            )
        elif stat.S_ISDIR(mode):
            stack = [root_path]
            while stack:
                current = stack.pop()
                try:
                    with _os.scandir(_native_path(current)) as scanned:
                        for entry in scanned:
                            candidate = current / entry.name
                            try:
                                cmode = entry.stat(follow_symlinks=False).st_mode
                            except OSError as exc:
                                raise OSError(
                                    f"fingerprint_source: could not stat {candidate} (nested entry)"
                                ) from exc
                            if stat.S_ISLNK(cmode):
                                _require_target_within_declared_roots(candidate)
                                entries[candidate] = "symlink"
                            elif stat.S_ISDIR(cmode):
                                stack.append(candidate)
                            elif stat.S_ISREG(cmode):
                                entries[candidate] = "file"
                            else:
                                raise _unsupported(candidate)
                except OSError as exc:
                    if str(exc).startswith("fingerprint_source:"):
                        raise
                    raise OSError(f"fingerprint_source: could not scan a directory: {exc}") from exc
        elif stat.S_ISREG(mode):
            entries[root_path] = "file"
        else:
            raise _unsupported(root_path, declared=True)

    def _reported_path(entry: Path) -> Path:
        if entry in reported_roots:
            return reported_roots[entry]
        for root_path in ordered_roots:
            if entry.is_relative_to(root_path):
                return reported_roots[root_path] / entry.relative_to(root_path)
        return entry

    def _label(f: Path) -> str:
        # The root's path relative to the common ancestor of every declared
        # root (see `_root_label`), never the root's bare basename (not
        # unique across declared roots) and never its absolute path
        # (would make the digest depend on checkout location).
        for root_path in (f,) if f in root_modes else ordered_roots:
            try:
                rel = f.relative_to(root_path)
            except ValueError:
                continue
            return _root_label(root_path) + "/" + rel.as_posix()
        return f.as_posix()

    return _fingerprint_entries(
        entries, label=_label, root_label=_root_label, roots=roots,
        normalize_link=_normalize_windows_extended_path if os.name == "nt" else str,
        path_type=Path, io_path=_native_path, reported_path=_reported_path,
        file_hashes=file_hashes, on_file=on_file, on_progress=on_progress,
        **({"parallel_reads": True} if parallel_reads else {}),
    )
