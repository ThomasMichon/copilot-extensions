"""Cold-session archival and archive-aware session access.

session-sync copies each Copilot session as a directory
``session-state/<id>/`` (``events.jsonl`` plus small sidecars). Very old,
inactive sessions are *cold*: safe to compress into a single per-session
archive to reclaim space -- ``events.jsonl`` is ~95% of the bytes and
compresses ~5x.

This module is the seam every reader/writer goes through so a session can be
either a **live directory** or a compressed **archive**, transparently:

- :class:`SessionRef` -- a handle over one session, ``kind`` ``"live"`` or
  ``"archive"``.
- :func:`iter_session_refs` / :func:`resolve_ref` -- discovery across a live
  ``session-state`` root plus any number of archive stores.
- :func:`read_member`, :func:`member_exists`, :func:`read_workspace`,
  :func:`materialize` -- archive-aware reads. Selection metadata
  (``workspace.yaml``/``origin.json``) is kept **uncompressed** beside each
  archive as a *sidecar*, so listing/selecting never hydrates a tarball; only
  content consumers pay a decompress. Transcript consumers use
  :func:`open_events_stream` / :func:`open_member_stream`, which read lazily
  so multi-gigabyte ``events.jsonl`` members are never held whole in memory.
- :func:`archive_session` / :func:`restore_session` -- the write path used by
  the on-device and hub compaction flows.

The compression codec is **pluggable** (:data:`CODECS`); the default
``targz`` uses only the standard library, keeping agent-logger free of a
compression dependency. ``zip`` adds bounded stored/deflated ZIP compatibility
without changing that default. A ``zstd`` codec can be registered later without
touching any call site.
"""

from __future__ import annotations

import atexit
import io
import json
import logging
import os
import shutil
import stat
import tarfile
import tempfile
import zipfile
import zlib
from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, TextIO

from agent_logger.journal_chain import (
    HEAD_SEGMENT,
    OpenSegment,
    iter_history_lines,
    live_segment_opener,
    segment_number,
)
from agent_logger.session_codecs import (
    ArchiveMemberDigest,
    _validate_member_name,
)
from agent_logger.session_codecs import (
    Codec as Codec,
)
from agent_logger.session_codecs import (
    TarGzCodec as TarGzCodec,
)
from agent_logger.session_codecs import (
    ZipCodec as ZipCodec,
)

if TYPE_CHECKING:
    # Deferred: agent_logger.catalog imports this module (for
    # iter_session_refs/read_review_annotations), so importing it at module
    # load time here would be circular. Only needed for the type hint below.
    from agent_logger.catalog import ReviewCatalogIndex

#: Subdirectory of ``~/.copilot`` holding live session directories.
SESSION_STATE_SUBDIR = "session-state"

#: Sidecar metadata kept uncompressed beside an archive for cheap selection.
#: These are the files the selection/listing/routing paths read; keeping them
#: out of the tarball means those paths never decompress anything.
#:
#: ``review-annotations.json`` is a durable, first-class annotation --
#: deliberately not a worktree-naming convention -- recording which external
#: work item(s) (e.g. a code-review PR) a session worked, so a consumer can
#: eventually query "every session that reviewed PR N" without sweeping every
#: session's raw transcript. Most sessions never write it;
#: :func:`read_review_annotations` returns ``[]`` when absent, exactly like
#: :func:`read_origin` returns ``{}``.
SIDECAR_MEMBERS: tuple[str, ...] = (
    "workspace.yaml",
    "origin.json",
    "review-annotations.json",
)

#: The sidecar member name for :func:`write_review_annotation` /
#: :func:`read_review_annotations`.
REVIEW_ANNOTATIONS_MEMBER = "review-annotations.json"

#: The member every real session has; used to tell a session dir from noise.
EVENTS_MEMBER = "events.jsonl"


# ---------------------------------------------------------------------------
# Codecs (pluggable)
# ---------------------------------------------------------------------------

#: Registered codecs, keyed by config name. Add ``zstd`` here to enable it.
CODECS: dict[str, Codec] = {c.name: c for c in (TarGzCodec(), ZipCodec())}


def _codecs_longest_suffix_first() -> list[Codec]:
    return sorted(
        (codec for codec in CODECS.values() if codec.suffix),
        key=lambda codec: (-len(codec.suffix), codec.suffix, codec.name),
    )


def archive_suffixes() -> tuple[str, ...]:
    """Snapshot current registered nonempty suffixes, unique and longest-first."""
    return tuple(dict.fromkeys(codec.suffix for codec in _codecs_longest_suffix_first()))


class _ArchiveSuffixes:
    """Keep legacy iteration callers responsive to registry changes."""

    def __iter__(self) -> Iterator[str]:
        return iter(archive_suffixes())


_ARCHIVE_SUFFIXES: Iterable[str] = _ArchiveSuffixes()


def get_codec(name: str) -> Codec:
    """Return the registered :class:`Codec` for ``name`` (default ``targz``)."""
    try:
        return CODECS[name]
    except KeyError:
        raise ValueError(
            f"unknown compression codec: {name!r} (known: {', '.join(sorted(CODECS))})"
        ) from None


def codec_for_archive(archive: Path) -> Codec:
    """Return the current codec with the longest matching filename suffix."""
    fname = archive.name
    for codec in _codecs_longest_suffix_first():
        if fname.endswith(codec.suffix):
            return codec
    raise ValueError(f"no codec for archive: {archive.name}")


def archive_stem(archive: Path) -> str | None:
    """Strip the longest registered suffix, or return ``None`` when unmatched."""
    fname = archive.name
    for suffix in archive_suffixes():
        if fname.endswith(suffix):
            return fname[: -len(suffix)]
    return None


_codec_for_archive = codec_for_archive


def _archive_stem(archive: Path) -> str:
    """Retain the legacy unknown-format filename fallback."""
    stem = archive_stem(archive)
    return archive.stem if stem is None else stem


# ---------------------------------------------------------------------------
# SessionRef -- a handle over one session (live dir or archive)
# ---------------------------------------------------------------------------


def _validate_session_id(session_id: str) -> None:
    try:
        normalized = _validate_member_name(session_id)
    except ValueError as exc:
        raise ValueError(f"unsafe session id: {session_id!r}") from exc
    if not session_id or normalized != session_id or "/" in session_id or "\\" in session_id:
        raise ValueError(f"unsafe session id: {session_id!r}")


@dataclass(frozen=True)
class SessionRef:
    """A single session, resolvable whether live or archived.

    Attributes:
        id: the session id (directory / archive stem).
        kind: ``"live"`` (a ``session-state/<id>/`` directory) or
            ``"archive"`` (a ``<store>/<id><suffix>`` compressed bundle).
        path: for ``live``, the session directory; for ``archive``, the
            archive file itself.
        store: for ``archive``, the directory holding the archive and its
            uncompressed sidecars; ``None`` for ``live``.
    """

    id: str
    kind: str
    path: Path
    store: Path | None = None

    def __post_init__(self) -> None:
        _validate_session_id(self.id)

    @property
    def is_archive(self) -> bool:
        return self.kind == "archive"

    def _sidecar(self, member: str) -> Path | None:
        """Path of the uncompressed sidecar for ``member``, if applicable."""
        if self.store is None or member not in SIDECAR_MEMBERS:
            return None
        return self.store / f"{self.id}.{member}"


def _sidecar_name(session_id: str, member: str) -> str:
    return f"{session_id}.{member}"


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def _iter_live_refs(state_root: Path) -> Iterator[SessionRef]:
    if not state_root.is_dir():
        return
    for d in state_root.iterdir():
        if d.is_dir() and (d / EVENTS_MEMBER).exists():
            yield SessionRef(id=d.name, kind="live", path=d)


def _logical_archive_digests(
    digests: dict[str, ArchiveMemberDigest], session_id: str
) -> dict[str, ArchiveMemberDigest]:
    """Normalize a validated ``<session_id>/`` wrapper prefix for overlap comparison."""
    if EVENTS_MEMBER in digests or not digests:
        return digests
    prefix = f"{session_id}/"
    if not all(name.startswith(prefix) and len(name) > len(prefix) for name in digests):
        return digests
    stripped = {name[len(prefix) :]: digest for name, digest in digests.items()}
    if EVENTS_MEMBER not in stripped or len(stripped) != len(digests):
        return digests
    return stripped


def _matching_archive_digests(refs: list[SessionRef]) -> dict[str, ArchiveMemberDigest]:
    first = refs[0]
    expected = _logical_archive_digests(
        _codec_for_archive(first.path).member_digests(first.path), first.id
    )
    if EVENTS_MEMBER not in expected:
        raise ValueError(f"session archive lacks {EVENTS_MEMBER}: {first.path}")
    for ref in refs[1:]:
        observed = _logical_archive_digests(
            _codec_for_archive(ref.path).member_digests(ref.path), ref.id
        )
        if observed != expected:
            raise ValueError(
                f"divergent session archive representations: {first.path} and {ref.path}"
            )
    return expected


def _select_archive(refs: list[SessionRef]) -> SessionRef:
    if not refs:
        raise ValueError("session archive disappeared before verification")
    if len(refs) > 1:
        _matching_archive_digests(refs)
    return refs[0]


def _archive_refs_for_id(session_id: str, store: Path) -> list[SessionRef]:
    return [
        SessionRef(id=session_id, kind="archive", path=path, store=store)
        for suffix in _ARCHIVE_SUFFIXES
        if (path := store / f"{session_id}{suffix}").is_file() and archive_stem(path) == session_id
    ]


def _iter_archive_refs(
    store: Path, *, shadowed_ids: set[str] | None = None
) -> Iterator[SessionRef]:
    if not store.is_dir():
        return

    def candidates() -> Iterator[list[SessionRef]]:
        with os.scandir(store) as entries:
            for entry in entries:
                if not entry.is_file() or not any(
                    entry.name.endswith(suffix) for suffix in _ARCHIVE_SUFFIXES
                ):
                    continue
                path = store / entry.name
                session_id = _archive_stem(path)
                if shadowed_ids is not None and session_id in shadowed_ids:
                    continue
                refs = _archive_refs_for_id(session_id, store)
                if not refs:
                    raise ValueError("session archive disappeared during discovery")
                if refs[0].path == path:
                    yield refs

    # Prevalidate the store, then revalidate each streamed observation.
    for refs in candidates():
        _select_archive(refs)
    for refs in candidates():
        yield _select_archive(refs)


def iter_session_refs(state_root: Path | None, *archive_stores: Path) -> Iterator[SessionRef]:
    """Yield every session across a live root and any archive stores.

    A live session shadows an archived one with the same id (a session being
    reactivated), so live refs are yielded first and duplicate archive ids are
    skipped. Same-store format overlaps require identical member contents;
    divergence fails before any archive from that store is yielded. Pass
    ``None`` for an archive-only source without a live store.
    """
    seen: set[str] = set()
    if state_root is not None:
        for ref in _iter_live_refs(state_root):
            seen.add(ref.id)
            yield ref
    for store in archive_stores:
        for ref in _iter_archive_refs(store, shadowed_ids=seen):
            if ref.id in seen:
                continue
            seen.add(ref.id)
            yield ref


def resolve_ref(session_id: str, state_root: Path, *archive_stores: Path) -> SessionRef | None:
    """Resolve one session id to a :class:`SessionRef` (live preferred)."""
    _validate_session_id(session_id)
    live = state_root / session_id
    if live.is_dir() and (live / EVENTS_MEMBER).exists():
        return SessionRef(id=session_id, kind="live", path=live)
    for store in archive_stores:
        candidates = _archive_refs_for_id(session_id, store)
        if candidates:
            return _select_archive(candidates)
    return None


# ---------------------------------------------------------------------------
# Archive-aware reads
# ---------------------------------------------------------------------------


def read_member(
    ref: SessionRef, member: str, *, max_bytes: int | None = None,
) -> bytes | None:
    """Return raw bytes of ``member`` for ``ref``, or ``None`` if absent.

    For an archive, sidecar members are served from the uncompressed sidecar
    (no decompress); other members are read out of the tarball.
    An explicit ``max_bytes`` selects strict, stable, no-follow reads without
    sidecar substitution; codecs without bounded support fail explicitly.
    """
    if max_bytes is not None:
        from agent_logger.usage_reader import read_session_member

        return read_session_member(ref, member, max_bytes=max_bytes)
    if ref.kind == "live":
        p = ref.path / member
        return p.read_bytes() if p.is_file() else None
    sidecar = ref._sidecar(member)
    if sidecar is not None and sidecar.is_file():
        return sidecar.read_bytes()
    return _codec_for_archive(ref.path).read_member(ref.path, member)


def read_text(ref: SessionRef, member: str, *, errors: str = "strict") -> str | None:
    """Return ``member`` decoded as UTF-8 text, or ``None`` if absent."""
    raw = read_member(ref, member)
    if raw is None:
        return None
    return raw.decode("utf-8", errors=errors)


def member_exists(ref: SessionRef, member: str) -> bool:
    """Whether ``member`` is present for ``ref`` (sidecar-aware)."""
    if ref.kind == "live":
        return (ref.path / member).is_file()
    sidecar = ref._sidecar(member)
    if sidecar is not None and sidecar.is_file():
        return True
    return member in set(_codec_for_archive(ref.path).list_members(ref.path))


def parse_workspace_text(text: str) -> dict[str, str]:
    """Parse ``workspace.yaml``'s simple ``key: value`` lines into a dict."""
    result: dict[str, str] = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            result[k.strip()] = v.strip()
    return result


def read_workspace(ref: SessionRef) -> dict[str, str]:
    """Return the parsed ``workspace.yaml`` for ``ref`` (``{}`` if missing)."""
    text = read_text(ref, "workspace.yaml", errors="replace")
    return parse_workspace_text(text) if text else {}


def read_origin(ref: SessionRef) -> dict[str, object]:
    """Return the parsed ``origin.json`` for ``ref`` (``{}`` if missing)."""
    text = read_text(ref, "origin.json", errors="replace")
    if not text:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _utcnow_iso() -> str:
    """The sortable UTC timestamp format review annotations are recorded in."""
    return datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")


def read_review_annotations(ref: SessionRef) -> list[dict[str, object]]:
    """Return this session's review-annotation entries (``[]`` if none).

    Each entry has at least ``repo``, ``pr_number``, ``role``, and
    ``recorded_at`` (see :func:`write_review_annotation`). A session most
    commonly carries zero or one entry; more than one means it worked
    multiple review-dispatch PRs.
    """
    text = read_text(ref, REVIEW_ANNOTATIONS_MEMBER, errors="replace")
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    return [entry for entry in data if isinstance(entry, dict)] if isinstance(data, list) else []


def write_review_annotation(
    session_dir: Path,
    *,
    repo: str,
    pr_number: int,
    role: str = "reviewer",
    recorded_at: str | None = None,
    index: ReviewCatalogIndex | None = None,
) -> None:
    """Append a review annotation to a **live** session's sidecar, idempotently.

    Only ever writes into a live session directory (``session_dir`` must
    already exist -- this never creates one): an archived session's sidecar
    is a read-only artifact produced by :func:`archive_session`, not a
    target for later mutation. A duplicate ``(repo, pr_number, role)`` entry
    is not re-appended (safe to call repeatedly from a backfill/sweep without
    growing the file unboundedly), but ``recorded_at`` on a genuinely new
    entry always reflects this call.

    When ``index`` (an :class:`agent_logger.catalog.ReviewCatalogIndex`) is
    given, the same fact is recorded into it -- the sidecar remains the
    durable source of truth; the index is a queryable derived cache kept in
    sync at the same call site. Recorded unconditionally (even for an
    already-present sidecar entry), so a caller that later adds ``index`` to
    an existing write path can pass it in to backfill the index as a side
    effect of ordinary re-annotation, without needing a separate rebuild.

    The read-modify-write is serialized with an advisory lock (colocated
    ``.lock`` file, the same cross-platform primitive
    :func:`agent_logger.sync.lock.sync_lock` uses elsewhere) so two
    concurrent callers annotating the same session never race -- one losing
    the other's update, or two temp files colliding on the same fixed name.
    The temp file itself is a unique per-call name (via
    :func:`tempfile.mkstemp` in the same directory) rather than a fixed
    ``.tmp`` suffix, for the same reason.

    Deferred import of :mod:`agent_logger.sync.lock` -- that package imports
    this module (for archive-aware session reads), so importing it at module
    load time here would be circular.
    """
    from agent_logger.sync.lock import sync_lock

    path = session_dir / REVIEW_ANNOTATIONS_MEMBER
    lock_path = session_dir / f"{REVIEW_ANNOTATIONS_MEMBER}.lock"

    with sync_lock(lock_path) as acquired:
        if not acquired:
            raise TimeoutError(f"timed out acquiring review-annotation lock for {session_dir}")
        try:
            existing_text = path.read_text(encoding="utf-8") if path.is_file() else "[]"
        except FileNotFoundError:
            existing_text = "[]"
        try:
            existing = json.loads(existing_text)
        except json.JSONDecodeError:
            existing = []
        entries: list[dict[str, object]] = (
            [e for e in existing if isinstance(e, dict)] if isinstance(existing, list) else []
        )

        for entry in entries:
            if (
                entry.get("repo") == repo
                and entry.get("pr_number") == pr_number
                and entry.get("role") == role
            ):
                if index is not None:
                    existing_recorded_at = entry.get("recorded_at")
                    index.record(
                        session_id=session_dir.name,
                        repo=repo,
                        pr_number=pr_number,
                        role=role,
                        recorded_at=existing_recorded_at
                        if isinstance(existing_recorded_at, str)
                        else (recorded_at or _utcnow_iso()),
                    )
                return

        new_recorded_at = recorded_at or _utcnow_iso()
        entries.append(
            {
                "repo": repo,
                "pr_number": pr_number,
                "role": role,
                "recorded_at": new_recorded_at,
            }
        )

        fd, tmp_name = tempfile.mkstemp(
            dir=session_dir, prefix=f"{REVIEW_ANNOTATIONS_MEMBER}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(entries))
            os.replace(tmp_name, path)
        except BaseException:
            with suppress(OSError):
                os.unlink(tmp_name)
            raise

        if index is not None:
            index.record(
                session_id=session_dir.name,
                repo=repo,
                pr_number=pr_number,
                role=role,
                recorded_at=new_recorded_at,
            )


@contextmanager
def materialize(ref: SessionRef) -> Iterator[Path]:
    """Yield a real on-disk session directory for ``ref``.

    For a live session this is the session directory itself (zero cost). For
    an archive it is a temporary directory the archive is extracted into,
    removed on exit -- so content consumers can keep using directory paths.
    """
    if ref.kind == "live":
        yield ref.path
        return
    tmp = Path(tempfile.mkdtemp(prefix=f"agentlog-{ref.id}-"))
    try:
        _codec_for_archive(ref.path).extract_all(ref.path, tmp)
        yield tmp
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


#: Temp dirs created by :func:`materialize_path`, removed at interpreter exit.
_MATERIALIZED_TEMPS: list[str] = []


def materialize_path(ref: SessionRef) -> Path:
    """Return a real session-directory Path for ``ref`` (non-scoped variant).

    For a live session, the directory itself. For an archive, a temp directory
    the archive is extracted into, cleaned up at interpreter exit. Prefer
    :func:`materialize` (a context manager) where the lifetime is naturally
    scoped; this suits short-lived CLIs that resolve a session by id, read it,
    and exit -- keeping the archive transparent to path-based call sites.
    """
    if ref.kind == "live":
        return ref.path
    tmp = Path(tempfile.mkdtemp(prefix=f"agentlog-{ref.id}-"))
    try:
        _codec_for_archive(ref.path).extract_all(ref.path, tmp)
    except Exception:
        # Never leak the temp dir if extraction fails (corrupt archive, unknown
        # codec, path-traversal guard) -- it was created before this point.
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    _MATERIALIZED_TEMPS.append(str(tmp))
    return tmp


@atexit.register
def _cleanup_materialized_temps() -> None:
    while _MATERIALIZED_TEMPS:
        shutil.rmtree(_MATERIALIZED_TEMPS.pop(), ignore_errors=True)


# ---------------------------------------------------------------------------
# Write path (used by the compaction flows)
# ---------------------------------------------------------------------------


def force_rmtree(path: Path) -> bool:
    """Remove a directory tree robustly; return ``True`` if it is gone after.

    A plain ``shutil.rmtree`` fails on Windows read-only files, and
    ``ignore_errors=True`` then silently *leaves the tree in place* -- which on a
    OneDrive hub (session dirs synced ``ReadOnly`` + as online-only reparse-point
    placeholders) makes reconciliation a no-op that mis-reports success. This
    clears the read-only attribute on every entry first, then removes, and
    verifies the tree is actually gone so callers count only real removals.
    Marked or unprovably disposable worktree-state evidence returns ``False``
    before permission changes or deletion.
    """
    from agent_logger.sync.worktree_state_preservation import require_disposable_tree

    if not path.exists():
        return True
    try:
        require_disposable_tree(path)
    except OSError as error:
        logging.getLogger("agent-logger.sessions").warning("retained session tree: %s", error)
        return False

    def _make_removable(p: Path) -> None:
        # OR-in owner write (clears the Windows read-only attribute); for a
        # directory also ensure read+traverse so ``rmtree`` can descend on POSIX.
        # SETTING the mode to ``S_IWRITE`` (0o200) alone strips a directory's
        # ``x`` bit, so on POSIX the recursive delete cannot enter the dir and
        # silently leaves the tree in place (the failure ``ignore_errors=True``
        # then hides), making reconciliation a no-op that mis-reports success.
        if p.is_symlink():
            return
        try:
            mode = p.stat().st_mode
        except OSError:
            mode = 0
        add = stat.S_IWUSR | stat.S_IRUSR
        if p.is_dir():
            add |= stat.S_IXUSR
        try:
            os.chmod(p, mode | add)
        except OSError:
            pass

    _make_removable(path)  # root first, so a read-only root dir stays traversable
    for p in path.rglob("*"):
        _make_removable(p)
    shutil.rmtree(path, ignore_errors=True)
    return not path.exists()


def is_archived(session_id: str, store: Path, codec: str = "targz") -> bool:
    """Whether ``session_id`` already has an archive in ``store``."""
    _validate_session_id(session_id)
    return (store / f"{session_id}{get_codec(codec).suffix}").is_file()


def archive_session(session_dir: Path, store: Path, *, codec: str = "targz") -> SessionRef:
    """Compress ``session_dir`` into ``store`` and write selector sidecars.

    Produces ``<store>/<id><suffix>`` (the bundle) plus uncompressed
    ``<store>/<id>.workspace.yaml`` / ``<id>.origin.json`` sidecars for cheap
    selection. Atomic: the archive is written to a temp name and renamed. The
    source directory is **not** removed -- callers decide whether to reclaim it
    once the archive is verified.
    """
    from agent_logger.sync.worktree_state_namespace import ordinary_publication
    from agent_logger.sync.worktree_state_preservation import (
        WorktreeStatePreservationError,
        require_disposable_tree,
    )

    require_disposable_tree(session_dir)
    session_id = session_dir.name
    _validate_session_id(session_id)
    codec_impl = get_codec(codec)
    with ordinary_publication(store, f"{session_id}{codec_impl.suffix}") as admitted:
        if admitted is None:
            raise WorktreeStatePreservationError("session archive would enter a typed-state namespace")
        return _archive_session(session_dir, admitted, session_id, codec_impl)


def _archive_session(
    session_dir: Path, store: Path, session_id: str, codec_impl: Codec,
) -> SessionRef:
    store.mkdir(parents=True, exist_ok=True)
    archive_path = store / f"{session_id}{codec_impl.suffix}"

    codec_impl.archive_dir(session_dir, archive_path)
    _select_archive(_archive_refs_for_id(session_id, store))

    for member in SIDECAR_MEMBERS:
        src = session_dir / member
        if src.is_file():
            dst = store / _sidecar_name(session_id, member)
            tmp = dst.with_name(dst.name + ".tmp")
            tmp.write_bytes(src.read_bytes())
            os.replace(tmp, dst)

    return SessionRef(id=session_id, kind="archive", path=archive_path, store=store)


def verify_archive(ref: SessionRef) -> bool:
    """Verify required content and equality of every same-ID representation."""
    if ref.kind != "archive":
        return False
    try:
        codec = _codec_for_archive(ref.path)
        overlaps = [
            ref,
            *(
                candidate
                for candidate in _archive_refs_for_id(ref.id, ref.store or ref.path.parent)
                if candidate.path != ref.path
            ),
        ]
        if len(overlaps) > 1:
            raw_members = list(_matching_archive_digests(overlaps))
        elif isinstance(codec, ZipCodec):
            raw_members = list(codec.member_digests(ref.path))
        else:
            raw_members = codec.list_members(ref.path)
        normalized = [_validate_member_name(member) for member in raw_members]
        if len(normalized) != len(set(normalized)):
            return False
        members = set(normalized)
    except (tarfile.TarError, zipfile.BadZipFile, zlib.error, EOFError, OSError, ValueError):
        return False
    return EVENTS_MEMBER in members


def restore_session(ref: SessionRef, dest_root: Path) -> Path:
    """Extract an archived session back to a live ``dest_root/<id>/`` dir."""
    if ref.kind != "archive":
        raise ValueError("restore_session requires an archive ref")
    dest = dest_root / ref.id
    _codec_for_archive(ref.path).extract_all(ref.path, dest)
    return dest


def remove_archive(ref: SessionRef) -> None:
    """Delete one representation, retaining shared sidecars while siblings remain."""
    if ref.kind != "archive" or ref.store is None:
        return
    ref.path.unlink(missing_ok=True)
    if _archive_refs_for_id(ref.id, ref.store):
        return
    for member in SIDECAR_MEMBERS:
        (ref.store / _sidecar_name(ref.id, member)).unlink(missing_ok=True)


@contextmanager
def open_member_stream(ref: SessionRef, member: str) -> Iterator[BinaryIO | None]:
    """Yield a lazily-read binary stream over ``member``, or ``None`` if absent.

    Unlike :func:`read_member`, the member is never materialized whole: live
    files are read from disk and archive members are decompressed on demand,
    so transcript-sized members stay bounded in memory.
    """
    if ref.kind == "live":
        path: Path | None = ref.path / member
    else:
        path = ref._sidecar(member)
    if path is not None and path.is_file():
        with open(path, "rb") as fh:
            yield fh
    elif ref.kind == "live":
        yield None
    else:
        with _codec_for_archive(ref.path).open_member(ref.path, member) as fh:
            yield fh


@contextmanager
def _open_text_member(ref: SessionRef, member: str) -> Iterator[TextIO | None]:
    with open_member_stream(ref, member) as raw:
        if raw is None:
            yield None
        else:
            text = io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="\n")
            try:
                yield text
            finally:
                # The owning context closes ``raw``; don't let the wrapper do it twice.
                text.detach()


@contextmanager
def open_events_stream(ref: SessionRef) -> Iterator[Iterator[str] | None]:
    """Yield the session's event history as lazily-decoded UTF-8 lines, or ``None``.

    Decoding is incremental (``errors="replace"``, lines split on ``\\n``
    only), matching a whole-file decode while keeping memory bounded for
    multi-gigabyte transcripts. Rotated ``events.<n>.jsonl`` segments are
    read oldest first without the head's link and checkpoint prefix, so the
    lines are the session's original history. ``None`` means the session has
    no ``events.jsonl``.
    """
    with ExitStack() as stack:
        head = stack.enter_context(_open_text_member(ref, EVENTS_MEMBER))
        if head is None:
            yield None
            return
        segments: list[OpenSegment] = []

        def segment_opener() -> OpenSegment:
            if not segments:
                if ref.kind == "live":
                    segments.append(live_segment_opener(ref.path))
                else:
                    # Extract every rotated segment in one archive pass rather
                    # than re-decompressing the archive for each segment.
                    tmp = Path(stack.enter_context(
                        tempfile.TemporaryDirectory(prefix="agent-logger-segments-")
                    ))
                    _codec_for_archive(ref.path).extract_members(
                        ref.path, tmp, lambda name: segment_number(name) is not None,
                    )
                    segments.append(live_segment_opener(tmp))
            return segments[0]

        def opener(name: str) -> AbstractContextManager[Iterable[str] | None]:
            if name == HEAD_SEGMENT:
                return nullcontext(head)
            return segment_opener()(name)

        lines = iter_history_lines(opener)
        try:
            yield lines
        finally:
            # Release any open segment before the extraction directory is removed.
            lines.close()
