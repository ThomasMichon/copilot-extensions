"""Bundle-level redaction for version-2 sharded ``usage-evidence`` artifacts.

When ``sync.redact_secrets`` is enabled, redacting individual shard files in
isolation can alter shard bytes while leaving the version-2 manifest pointing
to the pre-redaction filename, byte length, and SHA-256 digest. This module
transforms every referenced shard through :func:`protection.transform_file`,
recomputes content-addressed shard filenames and manifest metadata, and
transforms the manifest itself so published and archived bundles stay both
fully redacted and integrity-verifiable.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_logger.sync import protection as _protection
from agent_logger.sync.provenance import open_regular_no_follow
from agent_logger.usage_ledger import (
    ARTIFACT,
    MAX_BYTES,
    SCHEMA,
    UsageEvidenceError,
    _encode_bounded_json,
    load_sharded_evidence_manifest,
    usage_evidence_shard_name,
    usage_evidence_shard_number,
)

SourceRevision = tuple[int, int, int, int, int]


def _stat_identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _stat_revision(info: os.stat_result) -> SourceRevision:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class EvidenceBundleUnpublishedError(ValueError):
    """A shard or manifest in a sharded usage-evidence bundle was not published."""

    def __init__(
        self,
        member: str,
        outcome: _protection.Outcome,
        source_tuple: tuple[int, int],
    ) -> None:
        super().__init__(f"{member} {outcome.state} [{outcome.reason}]")
        self.member = member
        self.outcome = outcome
        self.source_tuple = source_tuple


@dataclass(frozen=True)
class RedactedEvidenceFile:
    source_name: str
    published_name: str
    data: bytes
    source_tuple: tuple[int, int]
    source_atime_ns: int
    source_mode: int
    outcome: _protection.Outcome


@dataclass(frozen=True)
class RedactedEvidenceBundle:
    shards: tuple[RedactedEvidenceFile, ...]
    manifest: RedactedEvidenceFile
    source_shard_names: frozenset[str]

    def all_files(self) -> tuple[RedactedEvidenceFile, ...]:
        return (*self.shards, self.manifest)


def _read_verified_file(
    path: Path,
    member: str,
    *,
    max_bytes: int,
    expected_snapshot: Mapping[str, SourceRevision] | None = None,
) -> tuple[bytes, os.stat_result]:
    with open_regular_no_follow(path) as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise UsageEvidenceError(f"usage evidence member is not a regular file: {member}")
        if expected_snapshot is not None:
            expected = expected_snapshot.get(member)
            if expected is None or _stat_identity(before) != expected[:4]:
                raise _protection.SourceChangedError(
                    f"source changed before redaction: {member}"
                )
        if before.st_size > max_bytes:
            raise UsageEvidenceError(f"usage evidence member exceeds byte budget: {member}")
        data = stream.read(max_bytes + 1)
        after = os.fstat(stream.fileno())
        if (
            len(data) > max_bytes
            or len(data) != before.st_size
            or _stat_revision(after) != _stat_revision(before)
        ):
            raise _protection.SourceChangedError(f"source changed during redaction: {member}")
    return data, before


def is_v2_usage_evidence_manifest(path: Path) -> bool:
    """Return ``True`` when *path* is an ordinary regular version-2 evidence manifest.

    Peeks the leading bytes first so unchanged large version-1 artifacts
    (carrying ``"records"``) return ``False`` without reading or JSON-decoding
    the full file.
    """
    try:
        with open_regular_no_follow(path) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
                return False
            head = stream.read(512)
            if b'"records"' in head and b'"shards"' not in head:
                return False
            raw = head + stream.read(MAX_BYTES + 1 - len(head))
    except OSError:
        return False
    if len(raw) > MAX_BYTES:
        return False
    try:
        doc = json.loads(raw)
    except (json.JSONDecodeError, UnicodeError, RecursionError):
        return False
    return (
        isinstance(doc, dict)
        and doc.get("schema") == SCHEMA
        and type(doc.get("version")) is int
        and doc.get("version") == 2
    )


def find_sharded_usage_evidence_session(
    source: Path, include_sessions: set[str] | None = None
) -> str | None:
    """Return the first selected session ID carrying v2 sharded usage evidence, or ``None``."""
    session_state = source / "session-state"
    if session_state.is_dir():
        if include_sessions is not None:
            for sid in sorted(include_sessions):
                if is_v2_usage_evidence_manifest(session_state / sid / ARTIFACT):
                    return sid
        else:
            try:
                with os.scandir(session_state) as entries:
                    names = sorted(
                        entry.name
                        for entry in entries
                        if not entry.name.startswith(".") and entry.is_dir(follow_symlinks=False)
                    )
            except OSError:
                names = []
            for sid in names:
                if is_v2_usage_evidence_manifest(session_state / sid / ARTIFACT):
                    return sid
    archived = source / "archived"
    if archived.is_dir():
        suffix = f".{ARTIFACT}"
        try:
            with os.scandir(archived) as entries:
                arc_names = sorted(entry.name for entry in entries)
        except OSError:
            arc_names = []
        for name in arc_names:
            if name.endswith(suffix) and len(name) > len(suffix):
                sid = name[: -len(suffix)]
                if (include_sessions is None or sid in include_sessions) and (
                    is_v2_usage_evidence_manifest(archived / name)
                ):
                    return sid
            pos = name.rfind(".usage-evidence.")
            if pos > 0 and usage_evidence_shard_number(name[pos + 1 :]) is not None:
                sid = name[:pos]
                if include_sessions is None or sid in include_sessions:
                    return sid
    return None


def redact_sharded_evidence_bundle(
    session_dir: Path,
    session_id: str,
    *,
    expected_snapshot: Mapping[str, SourceRevision] | None = None,
) -> RedactedEvidenceBundle | None:
    """Redact a version-2 sharded evidence bundle and rebuild manifest metadata.

    Returns ``None`` when ``usage-evidence.json`` is absent or not a version-2
    manifest (so version-1 single-file artifacts keep their normal per-file path).
    Raises :class:`EvidenceBundleUnpublishedError`, :class:`UsageEvidenceError`,
    :class:`_protection.SourceChangedError`, or :class:`OSError` fail-closed.
    """
    manifest_path = session_dir / ARTIFACT
    try:
        manifest_raw, manifest_stat = _read_verified_file(
            manifest_path, ARTIFACT, max_bytes=MAX_BYTES, expected_snapshot=expected_snapshot,
        )
    except FileNotFoundError:
        return None
    try:
        manifest_doc = json.loads(manifest_raw)
    except (json.JSONDecodeError, UnicodeError, RecursionError):
        return None
    if (
        not isinstance(manifest_doc, dict)
        or manifest_doc.get("schema") != SCHEMA
        or type(manifest_doc.get("version")) is not int
        or manifest_doc.get("version") != 2
    ):
        return None

    source_shards: dict[str, tuple[bytes, os.stat_result]] = {}

    def _read_source_shard(name: str, limit: int) -> bytes | None:
        try:
            data, info = _read_verified_file(
                session_dir / name, name, max_bytes=limit, expected_snapshot=expected_snapshot,
            )
        except FileNotFoundError:
            return None
        source_shards[name] = (data, info)
        return data

    # Validate complete source manifest and every referenced shard fail-closed.
    _, _, ordered_shard_names = load_sharded_evidence_manifest(
        manifest_doc,
        _read_source_shard,
        expected_session_id=session_id,
    )

    rebuilt_entries: list[dict[str, Any]] = []
    redacted_shards: list[RedactedEvidenceFile] = []
    manifest_entries_raw = manifest_doc["shards"]
    for idx, (source_name, raw_entry) in enumerate(
        zip(ordered_shard_names, manifest_entries_raw, strict=True), start=1,
    ):
        raw_bytes, info = source_shards[source_name]
        source_tuple = (info.st_size, info.st_mtime_ns)
        buf = io.BytesIO()
        outcome = _protection.transform_file(
            source_name,
            _protection.BoundedReader(io.BytesIO(raw_bytes), len(raw_bytes)),
            len(raw_bytes),
            buf.write,
        )
        if not outcome.published:
            raise EvidenceBundleUnpublishedError(source_name, outcome, source_tuple)
        redacted_bytes = buf.getvalue()
        if len(redacted_bytes) > MAX_BYTES:
            raise UsageEvidenceError(f"redacted usage evidence shard exceeds byte budget: {source_name}")
        new_sha = hashlib.sha256(redacted_bytes).hexdigest()
        new_name = usage_evidence_shard_name(idx, new_sha)
        rebuilt_entries.append(
            {
                "name": new_name,
                "record_count": raw_entry["record_count"],
                "sha256": new_sha,
                "bytes": len(redacted_bytes),
            }
        )
        redacted_shards.append(
            RedactedEvidenceFile(
                source_name=source_name,
                published_name=new_name,
                data=redacted_bytes,
                source_tuple=source_tuple,
                source_atime_ns=info.st_atime_ns,
                source_mode=stat.S_IMODE(info.st_mode),
                outcome=outcome,
            )
        )

    rebuilt_manifest_doc = dict(manifest_doc)
    rebuilt_manifest_doc["shards"] = rebuilt_entries
    rebuilt_manifest_bytes = _encode_bounded_json(rebuilt_manifest_doc, max_bytes=MAX_BYTES)
    if rebuilt_manifest_bytes is None:
        raise UsageEvidenceError("rebuilt usage evidence manifest exceeds byte budget")

    manifest_buf = io.BytesIO()
    manifest_outcome = _protection.transform_file(
        ARTIFACT,
        _protection.BoundedReader(
            io.BytesIO(rebuilt_manifest_bytes), len(rebuilt_manifest_bytes)
        ),
        len(rebuilt_manifest_bytes),
        manifest_buf.write,
    )
    manifest_source_tuple = (manifest_stat.st_size, manifest_stat.st_mtime_ns)
    if not manifest_outcome.published:
        raise EvidenceBundleUnpublishedError(ARTIFACT, manifest_outcome, manifest_source_tuple)
    final_manifest_bytes = manifest_buf.getvalue()
    if len(final_manifest_bytes) > MAX_BYTES:
        raise UsageEvidenceError("redacted usage evidence manifest exceeds byte budget")
    effective_manifest_outcome = _protection.Outcome(
        state=manifest_outcome.state,
        changed=manifest_outcome.changed or (final_manifest_bytes != manifest_raw),
        redacted=manifest_outcome.redacted,
        reason=manifest_outcome.reason,
    )

    manifest_file = RedactedEvidenceFile(
        source_name=ARTIFACT,
        published_name=ARTIFACT,
        data=final_manifest_bytes,
        source_tuple=manifest_source_tuple,
        source_atime_ns=manifest_stat.st_atime_ns,
        source_mode=stat.S_IMODE(manifest_stat.st_mode),
        outcome=effective_manifest_outcome,
    )
    return RedactedEvidenceBundle(
        shards=tuple(redacted_shards),
        manifest=manifest_file,
        source_shard_names=frozenset(ordered_shard_names),
    )


def _read_bounded_if_regular(path: Path, max_bytes: int) -> bytes | None:
    try:
        with open_regular_no_follow(path) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
                return None
            data = stream.read(max_bytes + 1)
    except OSError:
        return None
    return data if len(data) <= max_bytes else None


def _atomic_write_verified_file(
    dst: Path, data: bytes, *, atime_ns: int, mtime_ns: int, mode: int,
) -> None:
    from agent_logger.sync.protected_archive_receipts import _atomic_replace_regular
    from agent_logger.sync.targets import filesystem as _fs

    temp = dst.with_name(f".{dst.name}.{_fs.short_unique_id()}.tmp")
    temp_io = _fs._windows_extended_path(temp)
    try:
        with open(temp_io, "xb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.utime(temp_io, ns=(atime_ns, mtime_ns))
            os.chmod(temp_io, mode)
        except OSError:
            pass
        _atomic_replace_regular(temp, dst)
    finally:
        _fs._unlink_replace_target(temp)


def _same_exact_revision(src: Path, dst: Path) -> bool:
    """True when *src* and *dst* are ordinary regular files with identical size and mtime_ns."""
    from agent_logger.sync.targets import filesystem as _fs

    try:
        s_info = _fs._lstat(src)
        d_info = _fs._lstat(dst)
    except OSError:
        return False
    if (
        _fs.is_link_or_reparse(src, s_info.st_mode)
        or not stat.S_ISREG(s_info.st_mode)
        or _fs.is_link_or_reparse(dst, d_info.st_mode)
        or not stat.S_ISREG(d_info.st_mode)
    ):
        return False
    return s_info.st_size == d_info.st_size and s_info.st_mtime_ns == d_info.st_mtime_ns


def _list_dest_shard_names(dst_session: Path) -> set[str]:
    from agent_logger.sync.targets import filesystem as _fs

    try:
        with os.scandir(_fs._windows_extended_path(dst_session)) as listing:
            return {
                entry.name
                for entry in listing
                if usage_evidence_shard_number(entry.name) is not None
            }
    except OSError:
        return set()


def publish_unredacted_v2_evidence_bundle(
    src_session: Path,
    dst_session: Path,
) -> tuple[bool, int, int, int]:
    """Publish a v2 sharded evidence bundle shards-first with atomic manifest replace.

    Skips reading/hashing/decoding shard payloads when the destination already
    holds exact manifest bytes, up-to-date shard revisions, and no stale shards.
    Reuses verified identical existing shards, replaces differing shards
    atomically without pre-unlinking, rolls back only newly introduced shard
    names on failure, and always installs the source manifest before pruning
    stale destination shards.
    """
    from agent_logger.sync.targets import filesystem as _fs

    src_manifest = src_session / ARTIFACT
    if not is_v2_usage_evidence_manifest(src_manifest):
        return False, 0, 0, 0
    manifest_raw, manifest_stat = _read_verified_file(
        src_manifest, ARTIFACT, max_bytes=MAX_BYTES,
    )
    manifest_doc = json.loads(manifest_raw)
    dst_manifest = dst_session / ARTIFACT
    prior_dst_manifest_bytes = _read_bounded_if_regular(dst_manifest, MAX_BYTES)

    # Fast path: unchanged manifest bytes + up-to-date shard revisions + no stale shards.
    raw_entries = manifest_doc.get("shards")
    if (
        prior_dst_manifest_bytes == manifest_raw
        and isinstance(raw_entries, list)
        and raw_entries
        and all(
            isinstance(e, dict)
            and isinstance(e.get("name"), str)
            and usage_evidence_shard_number(e["name"]) is not None
            for e in raw_entries
        )
    ):
        fast_names = [e["name"] for e in raw_entries]
        if (
            all(
                _same_exact_revision(src_session / name, dst_session / name)
                for name in fast_names
            )
            and _list_dest_shard_names(dst_session) == set(fast_names)
        ):
            return True, 0, 0, len(fast_names) + 1

    source_shards: dict[str, tuple[bytes, os.stat_result]] = {}

    def _read_shard(name: str, limit: int) -> bytes | None:
        try:
            data, info = _read_verified_file(src_session / name, name, max_bytes=limit)
        except FileNotFoundError:
            return None
        source_shards[name] = (data, info)
        return data

    _, _, ordered_shards = load_sharded_evidence_manifest(
        manifest_doc, _read_shard, expected_session_id=src_session.name,
    )

    copied = 0
    nbytes = 0
    newly_created: list[Path] = []
    try:
        for shard_name in ordered_shards:
            shard_bytes, shard_stat = source_shards[shard_name]
            dst_shard = dst_session / shard_name
            existed_before = os.path.lexists(_fs._windows_extended_path(dst_shard))
            if existed_before:
                existing_shard_bytes = _read_bounded_if_regular(dst_shard, MAX_BYTES)
                if existing_shard_bytes == shard_bytes:
                    continue
            _atomic_write_verified_file(
                dst_shard,
                shard_bytes,
                atime_ns=shard_stat.st_atime_ns,
                mtime_ns=shard_stat.st_mtime_ns,
                mode=stat.S_IMODE(shard_stat.st_mode),
            )
            if not existed_before:
                newly_created.append(dst_shard)
            copied += 1
            nbytes += shard_stat.st_size
        if prior_dst_manifest_bytes != manifest_raw:
            _atomic_write_verified_file(
                dst_manifest,
                manifest_raw,
                atime_ns=manifest_stat.st_atime_ns,
                mtime_ns=manifest_stat.st_mtime_ns,
                mode=stat.S_IMODE(manifest_stat.st_mode),
            )
            copied += 1
            nbytes += manifest_stat.st_size
    except Exception:
        if _read_bounded_if_regular(dst_manifest, MAX_BYTES) == prior_dst_manifest_bytes:
            for path in newly_created:
                _fs._unlink_replace_target(path)
        raise

    keep = set(ordered_shards)
    for stale_name in sorted(_list_dest_shard_names(dst_session) - keep):
        _fs._unlink_replace_target(dst_session / stale_name)
    return True, copied, nbytes, len(ordered_shards) + 1


def try_publish_unredacted_v2_member(
    source: Path,
    dest: Path,
    rel: Path,
    seen_sessions: set[str],
    locked_paths: list[Path],
) -> tuple[bool, int, int, int, str | None]:
    """Handle one session member if it belongs to an unredacted v2 evidence bundle.

    Returns ``(handled, copied, nbytes, total_members, error_detail)``.
    """
    from agent_logger.sync.protected_archive_receipts import ProtectedArchiveError
    from agent_logger.sync.targets import filesystem as _fs
    from agent_logger.usage_ledger import is_usage_evidence_member

    parts = rel.parts
    if len(parts) != 3 or parts[0] != "session-state" or not is_usage_evidence_member(parts[2]):
        return False, 0, 0, 0, None
    sid = parts[1]
    if sid in seen_sessions:
        return True, 0, 0, 0, None
    try:
        handled, b_copied, b_bytes, b_total = publish_unredacted_v2_evidence_bundle(
            source / "session-state" / sid, dest / "session-state" / sid,
        )
    except (_fs._LockedSourceFile, _fs._SourceChangedDuringCopy, _protection.SourceChangedError):
        seen_sessions.add(sid)
        locked_paths.append(Path("session-state") / sid / ARTIFACT)
        return True, 0, 0, 0, None
    except (OSError, ProtectedArchiveError, UsageEvidenceError) as exc:
        return True, 0, 0, 0, f"copy failed for {rel}: {exc}"
    if handled:
        seen_sessions.add(sid)
        return True, b_copied, b_bytes, b_total, None
    return False, 0, 0, 0, None
