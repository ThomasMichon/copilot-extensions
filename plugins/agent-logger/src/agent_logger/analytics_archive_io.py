"""Single-pass bounded ZIP and TAR archive streaming helpers for analytics and corpus audit."""

from __future__ import annotations

import hashlib
import io
import zipfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from agent_logger import sessions
from agent_logger.journal_chain import (
    HEAD_SEGMENT,
    JournalChainStatus,
    OpenSegment,
    StreamingPrefixProbe,
    chain_status_from_prefixes,
    inspect_journal_chain,
    segment_number,
)
from agent_logger.session_codecs import (
    ArchiveMemberDigest,
    TarGzCodec,
    _check_tar_trailer,
    _copy_and_digest,
    _ExactSizeReader,
    _open_bounded_tar,
    _open_zip,
    _validate_member_name,
    _validate_tar_entry,
    _zip_members,
)

MAX_META_SIDECAR_BYTES = 1 * 1024 * 1024  # 1 MiB for workspace.yaml / origin.json
MAX_USAGE_EVIDENCE_BYTES = 16 * 1024 * 1024  # 16 MiB matching usage_reader bounds

META_MEMBER_LIMITS: dict[str, int] = {
    "workspace.yaml": MAX_META_SIDECAR_BYTES,
    "origin.json": MAX_META_SIDECAR_BYTES,
    "usage-evidence.json": MAX_USAGE_EVIDENCE_BYTES,
}


def detect_archive_wrapper_prefix(member_names: Iterable[str], session_id: str) -> str:
    """Return ``'<session_id>/'`` for a legacy wrapped archive, else ``''``."""
    names = [m for m in member_names if m]
    if not names or sessions.EVENTS_MEMBER in names:
        return ""
    prefix = f"{session_id}/"
    if not all(name.startswith(prefix) and len(name) > len(prefix) for name in names):
        return ""
    stripped = [name[len(prefix) :] for name in names]
    if sessions.EVENTS_MEMBER not in stripped or len(set(stripped)) != len(stripped):
        return ""
    return prefix


def is_journal_segment_name(name: str) -> bool:
    return name == HEAD_SEGMENT or segment_number(name) is not None


def zip_read_member_bounded(
    zf: zipfile.ZipFile,
    members: dict[str, zipfile.ZipInfo],
    name: str,
    *,
    max_bytes: int,
) -> bytes | None:
    info = members.get(name)
    if info is None:
        return None
    if info.file_size > max_bytes:
        raise ValueError(f"session ZIP member exceeds its requested byte limit: {name!r}")
    with zf.open(info) as source:
        data = source.read(info.file_size + 1)
    if len(data) != info.file_size:
        raise ValueError(f"truncated session ZIP member: {info.filename!r}")
    return data


def zip_segment_opener(
    zf: zipfile.ZipFile,
    members: dict[str, zipfile.ZipInfo],
    wrapper_prefix: str,
) -> OpenSegment:
    """Open journal segments directly from an already-validated ``ZipFile``."""

    @contextmanager
    def opener(name: str) -> Iterator[Iterable[str] | None]:
        info = members.get(f"{wrapper_prefix}{name}")
        if info is None:
            yield None
            return
        with zf.open(info) as source:
            reader = _ExactSizeReader(source, info.file_size, info.filename)
            with io.BufferedReader(reader) as raw:
                with io.TextIOWrapper(
                    raw, encoding="utf-8", errors="replace", newline="\n"
                ) as text:
                    yield text

    return opener


def peek_tar_first_member_name(archive: Path) -> str | None:
    """Read only the first non-root TAR header under the codec's byte/header budgets."""
    with _open_bounded_tar(archive) as tar:
        for info in tar:
            cleaned = info.name.replace("\\", "/").lstrip("./")
            if cleaned or not info.isdir():
                return info.name
        return None


@contextmanager
def open_tar_member_bounded(
    archive: Path,
    member: str,
    *,
    abandon_signal: list[bool] | None = None,
    capture_meta: dict[str, bytes | None] | None = None,
) -> Iterator[BinaryIO | None]:
    """Stream *member* lazily while enforcing the codec's full TAR budgets and checks."""
    target = _validate_member_name(member)
    names: set[str] = set()
    total = 0
    yielded = False
    with _open_bounded_tar(archive) as tar:
        for info in tar:
            name = _validate_tar_entry(info, names, total)
            if name is None:
                continue
            if name == target:
                source = tar.extractfile(info)
                if source is None:
                    raise ValueError(f"missing session archive member: {info.name!r}")
                yielded = True
                with source:
                    reader = _ExactSizeReader(source, info.size, info.name)
                    with io.BufferedReader(reader) as stream:
                        yield stream
                if abandon_signal:
                    return
                total += info.size
                continue
            source = tar.extractfile(info)
            if source is None:
                raise ValueError(f"missing session archive member: {info.name!r}")
            if capture_meta is not None and name in capture_meta:
                mlimit = META_MEMBER_LIMITS.get(name, MAX_USAGE_EVIDENCE_BYTES)
                if info.size > mlimit:
                    raise ValueError(
                        f"session archive member {name!r} exceeds byte budget "
                        f"({info.size} > {mlimit})"
                    )
                buf = io.BytesIO()
                with source:
                    copied = _copy_and_digest(source, buf, info.size, digest=False)
                if copied.size != info.size:
                    raise ValueError(f"truncated session archive member: {info.name!r}")
                capture_meta[name] = buf.getvalue()
                buf.close()
                total += copied.size
                continue
            with source:
                copied = _copy_and_digest(source, None, info.size, digest=False)
            if copied.size != info.size:
                raise ValueError(f"truncated session archive member: {info.name!r}")
            total += copied.size
        _check_tar_trailer(tar)
    if not yielded:
        yield None


def audit_archive_single_pass(
    archive: Path, session_id: str
) -> tuple[dict[str, ArchiveMemberDigest], str, JournalChainStatus]:
    """Compute member digests, wrapper prefix, and journal-chain status in ONE pass.

    Zero temporary disk usage for both ZIP and TAR.GZ archives.
    """
    codec = sessions.codec_for_archive(archive)
    if codec.name == "zip":
        with _open_zip(archive) as zf:
            members = _zip_members(zf)
            digests: dict[str, ArchiveMemberDigest] = {}
            for name, info in members.items():
                with zf.open(info) as source:
                    digest = _copy_and_digest(source, None, info.file_size)
                if digest.size != info.file_size:
                    raise ValueError(f"truncated session ZIP member: {info.filename!r}")
                digests[name] = digest
            wrap_prefix = detect_archive_wrapper_prefix(digests.keys(), session_id)
            chain = inspect_journal_chain(zip_segment_opener(zf, members, wrap_prefix))
            return digests, wrap_prefix, chain

    if isinstance(codec, TarGzCodec):
        wrap_candidate = f"{session_id}/"
        digests = {}
        root_prefixes: dict[str, tuple[str | None, str | None, bool, bool]] = {}
        wrapped_prefixes: dict[str, tuple[str | None, str | None, bool, bool]] = {}
        names: set[str] = set()
        total = 0
        with _open_bounded_tar(archive) as tar:
            for tinfo in tar:
                tname = _validate_tar_entry(tinfo, names, total)
                if tname is None:
                    continue
                probe: StreamingPrefixProbe | None = None
                probe_target: (
                    tuple[dict[str, tuple[str | None, str | None, bool, bool]], str] | None
                ) = None
                if "/" not in tname and is_journal_segment_name(tname):
                    probe = StreamingPrefixProbe()
                    probe_target = (root_prefixes, tname)
                elif tname.startswith(wrap_candidate):
                    logical = tname[len(wrap_candidate) :]
                    if "/" not in logical and is_journal_segment_name(logical):
                        probe = StreamingPrefixProbe()
                        probe_target = (wrapped_prefixes, logical)
                tsource = tar.extractfile(tinfo)
                if tsource is None:
                    raise ValueError(f"missing session archive member: {tinfo.name!r}")
                with tsource:
                    hasher = hashlib.sha256()
                    size = 0
                    while chunk := tsource.read(min(1024 * 1024, tinfo.size - size + 1)):
                        size += len(chunk)
                        if size > tinfo.size:
                            raise ValueError("session archive member exceeds its byte budget")
                        hasher.update(chunk)
                        if probe is not None:
                            probe.feed(chunk)
                    if size != tinfo.size:
                        raise ValueError(f"truncated session archive member: {tinfo.name!r}")
                    digests[tname] = ArchiveMemberDigest(size, hasher.hexdigest())
                if probe is not None and probe_target is not None:
                    probe_target[0][probe_target[1]] = probe.finish()
                total += size
            _check_tar_trailer(tar)
        wrap_prefix = detect_archive_wrapper_prefix(digests.keys(), session_id)
        chain = chain_status_from_prefixes(wrapped_prefixes if wrap_prefix else root_prefixes)
        return digests, wrap_prefix, chain

    from agent_logger.analytics_io import inspect_archive_journal_chain_bounded

    digests = codec.member_digests(archive)
    wrap_prefix = detect_archive_wrapper_prefix(digests.keys(), session_id)
    chain = inspect_archive_journal_chain_bounded(
        archive, session_id=session_id, wrapper_prefix=wrap_prefix
    )
    return digests, wrap_prefix, chain
