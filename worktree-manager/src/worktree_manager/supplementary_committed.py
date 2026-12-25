"""Batched, cached reads of committed bytes for supplementary planning.

A plan reads catalogs, manifests, registrations and project metadata from several pinned
commits. Spawning Git once or twice per file made planning cost grow with the number of
plugins (and with every Git process's pack-index start-up cost), so committed reads are
batched: one ``git ls-tree`` lists a whole set of paths and one ``git cat-file --batch``
returns every needed blob. Commit content is immutable, so listings and blobs are cached
per (repository, commit) for the life of the process, shared by every derivation in one
invocation, while each plan still re-binds its fetched default branch. The process-wide cache is
bounded; every reader a plan touches is additionally retained for that plan (``retained``), so
however many repositories participate, interleaved reads never lose prefetched blobs.

Paths come from adopter data, so a path unsafe as Git argv or batch input (NUL, line breaks, an
absolute or drive path, an empty, ``.`` or ``..`` segment, or a segment starting with ``-``) is never
sent to Git: ``prefetch`` skips it and ``show`` raises ``UnsafePath``, a ``NotRegular`` its callers
already report per source.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import subprocess

from agent_procutil import no_window_kwargs

from .git_routing import checkout_environment

REGULAR = (b"100644", b"100755")
# Windows command lines are limited to 32767 characters; leave room for the fixed arguments.
_COMMAND_BUDGET = 24_000
_CACHED_COMMITS = 8
_TIMEOUT = 120


class NotRegular(ValueError):
    """A committed path exists but is not a regular file (tree, symlink, submodule)."""


class UnsafePath(NotRegular):
    """A requested path is unsafe to pass to Git; it is never read."""


def path_violation(path: str) -> str | None:
    """Why ``path`` is not a safe, contained, repository-relative Git path; ``None`` when it is."""
    if not path:
        return "is empty"
    if any(character in path for character in "\0\n\r"):
        return "contains a NUL or line break"
    if PurePosixPath(path).is_absolute() or PureWindowsPath(path).drive or PureWindowsPath(path).is_absolute():
        return "is absolute"
    for part in path.split("/"):
        if part in {"", ".", ".."}:
            return "has an empty, '.' or '..' segment"
        if part.startswith("-"):
            return "has a segment starting with '-'"
    return None


def run_git(root: Path, *args: str, stdin: bytes | None = None, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    """One isolated Git process: inherited repository selectors never redirect it."""
    result = subprocess.run(
        ["git", "-C", str(root), *args], input=stdin, capture_output=True, timeout=_TIMEOUT, check=False,
        env=checkout_environment(os.environ), **no_window_kwargs(),
    )
    if check and result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise ValueError(f"git {' '.join(args)} failed in {root}: {detail}")
    return result


class CommitReader:
    """Committed regular-file bytes at one commit, listed and read in batches."""

    def __init__(self, root: Path, commit: str) -> None:
        self.root, self.commit = root, commit
        # path -> (mode, type, oid); a requested path that is absent maps to None.
        self._entries: dict[str, tuple[bytes, bytes, str] | None] = {}
        self._blobs: dict[str, bytes] = {}

    def prefetch(self, paths: Iterable[str]) -> None:
        """List every unknown path in as few ``ls-tree`` calls as fit, then read their blobs at once."""
        pending = sorted({path for path in paths if path_violation(path) is None and path not in self._entries})
        chunk: list[str] = []
        size = 0
        for path in pending:
            if chunk and size + len(path) + 3 > _COMMAND_BUDGET:
                self._list(chunk)
                chunk, size = [], 0
            chunk.append(path)
            size += len(path) + 3
        if chunk:
            self._list(chunk)
        wanted = sorted({
            entry[2] for path in pending
            if (entry := self._entries.get(path)) is not None and entry[0] in REGULAR and entry[2] not in self._blobs
        })
        if wanted:
            self._read(wanted)

    def _list(self, paths: list[str]) -> None:
        # Literal paths; ``-r -t`` reports a requested directory as a tree entry (and recurses into
        # it), so a directory or submodule standing where a file belongs is visible, never absent.
        listed = run_git(
            self.root, "--literal-pathspecs", "ls-tree", "-r", "-t", "-z", "--full-tree", self.commit, "--", *paths,
        ).stdout
        seen: dict[str, tuple[bytes, bytes, str]] = {}
        for record in listed.split(b"\0"):
            if not record:
                continue
            meta, _, raw_path = record.partition(b"\t")
            fields = meta.split()
            if len(fields) != 3:
                continue
            seen[raw_path.decode("utf-8", "surrogateescape")] = (fields[0], fields[1], fields[2].decode("ascii"))
        self._entries.update(seen)
        for path in paths:
            self._entries.setdefault(path, None)

    def _read(self, oids: list[str]) -> None:
        output = run_git(self.root, "cat-file", "--batch", stdin=("\n".join(oids) + "\n").encode("ascii")).stdout
        offset = 0
        for oid in oids:
            end = output.index(b"\n", offset)
            header = output[offset:end].split()
            if len(header) != 3 or header[1] != b"blob" or header[0].decode("ascii") != oid:
                raise ValueError(f"git cat-file returned an unexpected object for {oid}")
            start = end + 1
            length = int(header[2])
            self._blobs[oid] = output[start:start + length]
            offset = start + length + 1

    def show(self, path: str) -> bytes | None:
        """A committed regular file's bytes, ``None`` when absent; any other entry raises."""
        if not path:
            return None
        violation = path_violation(path)
        if violation is not None:
            raise UnsafePath(f"committed path {path!r} {violation}")
        if path not in self._entries:
            self.prefetch((path,))
        entry = self._entries[path]
        if entry is None:
            return None
        if entry[0] not in REGULAR:
            raise NotRegular(f"{path} is not a regular committed file")
        if entry[2] not in self._blobs:
            self._read([entry[2]])
        return self._blobs[entry[2]]


_READERS: OrderedDict[tuple[str, str], CommitReader] = OrderedDict()
_RETAINED: ContextVar[dict[tuple[str, str], CommitReader] | None] = ContextVar("supplementary_committed_retained", default=None)


@contextmanager
def retained() -> Iterator[None]:
    """Keep every reader used inside this scope (one plan) alive until it ends; reentrant."""
    if _RETAINED.get() is not None:
        yield
        return
    token = _RETAINED.set({})
    try:
        yield
    finally:
        _RETAINED.reset(token)


def reader(root: Path, commit: str) -> CommitReader:
    """The process-wide reader for ``commit`` of ``root``; immutable content is safely shared."""
    key = (str(root), commit)
    scope = _RETAINED.get()
    found = (scope.get(key) if scope is not None else None) or _READERS.pop(key, None) or CommitReader(root, commit)
    _READERS.pop(key, None)
    if scope is not None:
        scope[key] = found
    _READERS[key] = found
    while len(_READERS) > _CACHED_COMMITS:
        _READERS.popitem(last=False)
    return found


def clear() -> None:
    """Forget cached listings and blobs (tests measuring cold reads)."""
    _READERS.clear()
