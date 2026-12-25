"""Bounded, stable, archive-aware transcript evidence reads."""

from __future__ import annotations

import io
import json
import os
import tarfile
import zipfile
import zlib
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any, BinaryIO, NoReturn

from agent_logger.journal_chain import (
    PrefixFilter,
    history_start,
    predecessor_names,
    segment_number,
)
from agent_logger.session_codecs import (
    _file_identity,
    _file_revision,
    _validate_read_limit,
    _validate_source_member_name,
)
from agent_logger.sessions import EVENTS_MEMBER, SessionRef, codec_for_archive
from agent_logger.sync.publication_directory import publication_directory
from agent_logger.usage_ledger import (
    MAX_BYTES as MAX_EVIDENCE_BYTES,
    MAX_SHARDS as MAX_EVIDENCE_SHARDS,
    UsageEvidenceError,
    is_usage_evidence_member,
)
from agent_logger.usage_transcript import MAX_EVENTS, MAX_LINE_BYTES, MAX_TRANSCRIPT_BYTES


@contextmanager
def _live_member(
    ref: SessionRef, member: str, max_bytes: int,
) -> Iterator[BinaryIO | None]:
    with publication_directory(ref.path, create=False) as directory:
        try:
            stream = directory.open(member)
        except FileNotFoundError:
            yield None
            return
        with stream:
            before = os.fstat(stream.fileno())
            named_before = directory.stat(member)
            revision = _file_revision(before)
            if _file_identity(before) != _file_identity(named_before):
                raise UsageEvidenceError("session member changed while opening")
            if before.st_size > max_bytes:
                raise UsageEvidenceError("session member byte limit exceeded")
            yield stream
            if stream.tell() != before.st_size or (
                revision != _file_revision(os.fstat(stream.fileno()))
                or _file_revision(named_before) != _file_revision(directory.stat(member))
            ):
                raise UsageEvidenceError("session member changed during reading")


def read_session_member(
    ref: SessionRef, member: str, *, max_bytes: int,
) -> bytes | None:
    """Read a canonical bare member within a preallocation bound, without extraction.

    Missing members return ``None``. Unsafe paths, changed evidence, unsupported
    codecs, and exhausted limits raise :class:`UsageEvidenceError`.
    Archive reads use the container itself, not an unverified metadata sidecar.
    """
    try:
        _validate_read_limit(max_bytes)
        _validate_source_member_name(member)
        if not member or "/" in member or "\\" in member:
            raise UsageEvidenceError("session member must be a canonical bare filename")
        if ref.kind == "live":
            with _live_member(ref, member, max_bytes) as stream:
                if stream is None:
                    return None
                return stream.read(min(max_bytes, os.fstat(stream.fileno()).st_size) + 1)
        if ref.kind != "archive":
            raise UsageEvidenceError(f"unsupported session reference kind: {ref.kind!r}")
        data = codec_for_archive(ref.path).read_member_bounded(
            ref.path, member, max_bytes=max_bytes,
        )
        if data is not None and (not isinstance(data, bytes) or len(data) > max_bytes):
            raise UsageEvidenceError("codec violated its bounded member read contract")
        return data
    except UsageEvidenceError:
        raise
    except (OSError, ValueError, EOFError, tarfile.TarError, zipfile.BadZipFile, zlib.error) as exc:
        raise UsageEvidenceError(f"cannot read bounded session member: {exc}") from exc


def read_session_evidence_members(ref: SessionRef) -> dict[str, bytes]:
    """Read ``usage-evidence.json`` and its canonical shards in one archive pass.

    Enforces ``MAX_EVIDENCE_BYTES`` per member before buffering so an oversized
    shard cannot consume memory beyond the single-artifact ceiling.
    """
    if ref.kind != "archive":
        raise UsageEvidenceError(f"unsupported archive reference kind: {ref.kind!r}")
    from agent_logger.session_codecs import (
        TarGzCodec,
        _check_tar_trailer,
        _copy_and_digest,
        _open_bounded_tar,
        _open_zip,
        _validate_tar_entry,
        _zip_members,
    )

    max_total = MAX_EVIDENCE_BYTES * (MAX_EVIDENCE_SHARDS + 1)
    try:
        codec = codec_for_archive(ref.path)
        if isinstance(codec, TarGzCodec):
            members: dict[str, bytes] = {}
            names: set[str] = set()
            total = 0
            selected_total = 0
            with _open_bounded_tar(ref.path) as tar:
                for info in tar:
                    name = _validate_tar_entry(info, names, total)
                    if name is None:
                        continue
                    source = tar.extractfile(info)
                    if source is None:
                        raise UsageEvidenceError(f"missing session archive member: {info.name!r}")
                    if is_usage_evidence_member(name):
                        if info.size > MAX_EVIDENCE_BYTES:
                            raise UsageEvidenceError("accounting artifact byte limit exceeded")
                        selected_total += info.size
                        if selected_total > max_total:
                            raise UsageEvidenceError("session evidence exceeds aggregate byte budget")
                        buf = io.BytesIO()
                        with source:
                            copied = _copy_and_digest(source, buf, info.size, digest=False)
                        if copied.size != info.size:
                            raise UsageEvidenceError(
                                f"truncated session archive member: {info.name!r}"
                            )
                        members[name] = buf.getvalue()
                        buf.close()
                        total += copied.size
                    else:
                        with source:
                            copied = _copy_and_digest(source, None, info.size, digest=False)
                        if copied.size != info.size:
                            raise UsageEvidenceError(
                                f"truncated session archive member: {info.name!r}"
                            )
                        total += copied.size
                _check_tar_trailer(tar)
            return members

        if codec.name == "zip":
            members = {}
            selected_total = 0
            with _open_zip(ref.path) as zf:
                zip_index = _zip_members(zf)
                for name, zinfo in zip_index.items():
                    if not is_usage_evidence_member(name):
                        continue
                    if zinfo.file_size > MAX_EVIDENCE_BYTES:
                        raise UsageEvidenceError("accounting artifact byte limit exceeded")
                    selected_total += zinfo.file_size
                    if selected_total > max_total:
                        raise UsageEvidenceError("session evidence exceeds aggregate byte budget")
                    with zf.open(zinfo) as zsrc:
                        data = zsrc.read(zinfo.file_size + 1)
                    if len(data) != zinfo.file_size:
                        raise UsageEvidenceError(f"truncated session archive member: {name!r}")
                    members[name] = data
            return members

        members = codec.read_members_bounded(
            ref.path,
            is_usage_evidence_member,
            max_bytes=max_total,
        )
    except UsageEvidenceError:
        raise
    except _ARCHIVE_ERRORS as exc:
        raise UsageEvidenceError(f"cannot read bounded session evidence: {exc}") from exc
    if not isinstance(members, dict):
        raise UsageEvidenceError("codec violated its bounded member read contract")
    total = 0
    for name, data in members.items():
        if (
            not isinstance(name, str)
            or not is_usage_evidence_member(name)
            or not isinstance(data, bytes)
            or len(data) > MAX_EVIDENCE_BYTES
        ):
            raise UsageEvidenceError("codec violated its bounded member read contract")
        total += len(data)
        if total > max_total:
            raise UsageEvidenceError("session evidence exceeds aggregate byte budget")
    return members


def _invalid_constant(value: str) -> NoReturn:
    raise ValueError("nonfinite JSON constant")


class _EventReader:
    """Accumulate complete events across segments under one shared bound."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.consumed = 0

    def read(
        self, stream: BinaryIO, prefix: PrefixFilter | None = None,
        on_link: Callable[[str], None] | None = None,
    ) -> None:
        events = self.events
        while True:
            # One sentinel byte detects overflow without allocating the next event.
            remaining = min(MAX_LINE_BYTES, MAX_TRANSCRIPT_BYTES - self.consumed)
            line = stream.readline(1 if len(events) >= MAX_EVENTS else remaining + 1)
            if not line:
                return
            self.consumed += len(line)
            if (
                len(line) > MAX_LINE_BYTES
                or self.consumed > MAX_TRANSCRIPT_BYTES
                or len(events) >= MAX_EVENTS
            ):
                raise UsageEvidenceError("transcript read limit exceeded")
            if not line.endswith(b"\n"):
                raise UsageEvidenceError("transcript has an unstable partial tail")
            if prefix is not None:
                history, previous = prefix.accept(line)
                if previous is not None and on_link is not None:
                    on_link(previous)
                if not history:
                    continue
            try:
                event = json.loads(line.decode("utf-8"), parse_constant=_invalid_constant)
            except UnicodeError as exc:
                raise UsageEvidenceError("transcript contains invalid UTF-8") from exc
            except (ValueError, RecursionError) as exc:
                raise UsageEvidenceError("transcript contains invalid JSON") from exc
            if not isinstance(event, dict):
                raise UsageEvidenceError("transcript event is not an object")
            events.append(event)


def _read_chain(
    head: BinaryIO, open_segment: Callable[[str], AbstractContextManager[BinaryIO | None]],
) -> list[dict[str, Any]]:
    """Read a rotated journal's original history: predecessors, then the head.

    The head is read in one pass; its leading link record triggers the
    predecessor reads before any of its own history is kept.
    """
    reader = _EventReader()

    def read_previous(name: str) -> str | bool | None:
        with open_segment(name) as stream:
            if stream is None:
                return False
            found, _ = history_start(stream, MAX_LINE_BYTES)
            stream.seek(0, os.SEEK_END)
            return found

    def on_link(previous: str) -> None:
        for name in predecessor_names(previous, read_previous):
            with open_segment(name) as stream:
                if stream is None:
                    raise UsageEvidenceError("rotated transcript segment changed during reading")
                reader.read(stream, PrefixFilter())

    reader.read(head, PrefixFilter(), on_link)
    return reader.events


_ARCHIVE_ERRORS = (
    OSError, ValueError, EOFError, tarfile.TarError, zipfile.BadZipFile, zlib.error,
)


def _chain_member(name: str) -> bool:
    return name == EVENTS_MEMBER or segment_number(name) is not None


def _read_archived_chain(ref: SessionRef) -> dict[str, bytes]:
    """Read the head and every rotated segment in one bounded archive traversal.

    The chain shares one transcript bound, so the selected members' combined
    size is bounded by it rather than decompressing the archive per segment.
    """
    try:
        members = codec_for_archive(ref.path).read_members_bounded(
            ref.path, _chain_member, max_bytes=MAX_TRANSCRIPT_BYTES,
        )
    except _ARCHIVE_ERRORS as exc:
        raise UsageEvidenceError(f"cannot read bounded session member: {exc}") from exc
    if (
        not isinstance(members, dict)
        or any(not _chain_member(name) or not isinstance(data, bytes)
               for name, data in members.items())
        or sum(len(data) for data in members.values()) > MAX_TRANSCRIPT_BYTES
    ):
        raise UsageEvidenceError("codec violated its bounded member read contract")
    return members


def read_session_events(ref: SessionRef) -> list[dict[str, Any]]:
    """Return complete JSONL objects transiently; reject partial or changed evidence.

    A rotated journal is read as its original history across ``events.<n>.jsonl``
    predecessors, under one shared transcript bound.
    """
    try:
        if ref.kind == "live":
            def live(name: str) -> AbstractContextManager[BinaryIO | None]:
                return _live_member(ref, name, MAX_TRANSCRIPT_BYTES)

            with live(EVENTS_MEMBER) as stream:
                if stream is None:
                    raise UsageEvidenceError("session transcript is missing")
                return _read_chain(stream, live)

        if ref.kind != "archive":
            raise UsageEvidenceError(f"unsupported session reference kind: {ref.kind!r}")
        members = _read_archived_chain(ref)

        @contextmanager
        def archived(name: str) -> Iterator[BinaryIO | None]:
            data = members.get(name)
            if data is None:
                yield None
                return
            with io.BytesIO(data) as stream:
                yield stream

        with archived(EVENTS_MEMBER) as stream:
            if stream is None:
                raise UsageEvidenceError("session transcript is missing")
            return _read_chain(stream, archived)
    except UsageEvidenceError:
        raise
    except (OSError, ValueError) as exc:
        raise UsageEvidenceError(f"cannot read bounded session transcript: {exc}") from exc
