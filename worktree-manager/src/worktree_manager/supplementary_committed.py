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

Git itself may fail: an ``ls-tree`` error, a blob missing from the object store, or a batch process
that dies or returns garbled output. ``prefetch`` never raises; whatever a failed batch did return
is kept, and ``show`` restarts Git once for each path still unread (a fresh listing or a fresh
single-blob batch). A path that still cannot be read raises ``ReadFailed``, which the roster
reports against the one source that owns the path. Failures are remembered per path for one plan
(one ``retained`` scope), so a broken repository costs one retry per path, never a loop, while a
later plan retries it: repairing the object store or outliving a transient Git failure makes the
source readable again without restarting the process. Successfully read bytes stay cached.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import subprocess

from agent_procutil import no_window_kwargs

from .git_routing import checkout_environment

REGULAR = (b"100644", b"100755")
# Windows command lines are limited to 32767 UTF-16 code units; leave room for the fixed arguments.
_COMMAND_BUDGET = 24_000
_CACHED_COMMITS = 8
_TIMEOUT = 120


class NotRegular(ValueError):
    """A committed path exists but is not a regular file (tree, symlink, submodule)."""


class UnsafePath(NotRegular):
    """A requested path is unsafe to pass to Git; it is never read."""


class ReadFailed(ValueError):
    """Git could not list or read a committed path; the owning source is unavailable, not malformed."""


_GIT_ERRORS = (ValueError, OSError, subprocess.SubprocessError)


def path_violation(path: str) -> str | None:
    """Why ``path`` is not a safe, contained, repository-relative Git path; ``None`` when it is."""
    if not path:
        return "is empty"
    if any(character in path for character in "\0\n\r"):
        return "contains a NUL or line break"
    if any(ord(character) < 0x20 or 0x7F <= ord(character) <= 0x9F for character in path):
        return "contains a control character"
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return "is not valid UTF-8 text"
    if PurePosixPath(path).is_absolute() or PureWindowsPath(path).drive or PureWindowsPath(path).is_absolute():
        return "is absolute"
    for part in path.split("/"):
        if part in {"", ".", ".."}:
            return "has an empty, '.' or '..' segment"
        if part.startswith("-"):
            return "has a segment starting with '-'"
    return None


def argument_units(argument: str) -> int:
    """UTF-16 code units ``argument`` adds to a Windows command line, quoted, with its separator."""
    return len(subprocess.list2cmdline([argument]).encode("utf-16-le")) // 2 + 1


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
        # oids the object store reported missing, and paths whose restarted read also failed.
        self._missing: set[str] = set()
        self._failed: dict[str, str] = {}

    def expire_failures(self) -> None:
        """Forget failure markers (not cached bytes) so a new plan retries what failed before."""
        self._missing.clear()
        self._failed.clear()

    def prefetch(self, paths: Iterable[str]) -> None:
        """List every unknown path in as few ``ls-tree`` calls as fit, then read their blobs at once.

        Never raises: a failed listing or batch leaves its paths unread, for ``show`` to retry once.
        """
        try:
            self._prefetch(paths)
        except _GIT_ERRORS:
            pass  # prefetching is only batching; ``show`` reads and reports each path itself

    def _prefetch(self, paths: Iterable[str]) -> None:
        pending = sorted({path for path in paths if path_violation(path) is None and path not in self._entries})
        chunk: list[str] = []
        size = 0
        for path in pending:
            units = argument_units(path)
            if chunk and size + units > _COMMAND_BUDGET:
                self._attempt(self._list, chunk)
                chunk, size = [], 0
            chunk.append(path)
            size += units
        if chunk:
            self._attempt(self._list, chunk)
        wanted = sorted({
            entry[2] for path in pending
            if (entry := self._entries.get(path)) is not None and entry[0] in REGULAR
            and entry[2] not in self._blobs and entry[2] not in self._missing
        })
        if wanted:
            self._attempt(self._read, wanted)

    @staticmethod
    def _attempt(operation: Callable[[list[str]], None], items: list[str]) -> None:
        try:
            operation(items)
        except _GIT_ERRORS:
            pass  # whatever is still unread is retried, on a fresh process, by ``show``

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
        # Each record is validated before it is kept, so a batch that died or was garbled part way
        # keeps the blobs it fully returned and raises for the rest.
        for oid in oids:
            end = output.find(b"\n", offset)
            header = output[offset:end].split() if end >= 0 else []
            if header == [oid.encode("ascii"), b"missing"]:
                self._missing.add(oid)
                offset = end + 1
                continue
            if len(header) != 3 or header[0] != oid.encode("ascii") or header[1] != b"blob" or not header[2].isdigit():
                raise ValueError(f"git cat-file returned an unexpected record for {oid}")
            start = end + 1
            length = int(header[2])
            if output[start + length:start + length + 1] != b"\n":
                raise ValueError(f"git cat-file returned a truncated blob for {oid}")
            self._blobs[oid] = output[start:start + length]
            offset = start + length + 1

    def show(self, path: str) -> bytes | None:
        """A committed regular file's bytes, ``None`` when absent; any other entry raises."""
        if not path:
            return None
        violation = path_violation(path)
        if violation is not None:
            raise UnsafePath(f"committed path {path!r} {violation}")
        if path in self._failed:
            raise ReadFailed(self._failed[path])
        try:
            if path not in self._entries:
                self._list([path])
            entry = self._entries[path]
            if entry is None:
                return None
            if entry[0] not in REGULAR:
                raise NotRegular(f"{path} is not a regular committed file")
            if entry[2] not in self._blobs and entry[2] not in self._missing:
                self._read([entry[2]])
            if entry[2] in self._missing:
                raise ValueError(f"object {entry[2]} is missing from the object store")
        except NotRegular:
            raise
        except _GIT_ERRORS as error:
            self._failed[path] = f"cannot read committed {path} at {self.commit[:12]} in {self.root}: {error}"
            raise ReadFailed(self._failed[path]) from None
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
    """The process-wide reader for ``commit`` of ``root``; immutable content is safely shared.

    Failure markers belong to one plan: the first use of a reader in a ``retained`` scope (or any
    use outside one) expires them, so an earlier plan's failures never poison a later one.
    """
    key = (str(root), commit)
    scope = _RETAINED.get()
    held = scope.get(key) if scope is not None else None
    found = held or _READERS.pop(key, None) or CommitReader(root, commit)
    if held is None:
        found.expire_failures()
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
