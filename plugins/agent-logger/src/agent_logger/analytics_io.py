"""Bounded-memory session event streaming, single-pass archive staging, and provenance."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import tempfile
import zipfile
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from agent_logger import sessions
from agent_logger.journal_chain import (
    HEAD_SEGMENT,
    JournalChainStatus,
    OpenSegment,
    StreamingPrefixProbe,
    _read_prefix_status,
    chain_status_from_prefixes,
    inspect_journal_chain,
    is_plain_segment,
    iter_history_lines_with_status,
    live_segment_opener,
    segment_number,
)
from agent_logger.session_codecs import (
    MAX_ARCHIVE_BYTES,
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

_SCHEMA_ERA_BY_SOURCE: dict[str, str] = {
    "transcript-usage-record": "usage-record",
    "transcript-assistant-usage": "assistant-usage",
    "usage-evidence": "usage-evidence",
    "shutdown-snapshot": "shutdown-snapshot",
    "none": "no-usage",
}

_ARCHIVE_META_NAMES: frozenset[str] = frozenset({
    "workspace.yaml",
    "origin.json",
    "usage-evidence.json",
})

_MAX_META_SIDECAR_BYTES = 1 * 1024 * 1024  # 1 MiB for workspace.yaml / origin.json
_MAX_USAGE_EVIDENCE_BYTES = 16 * 1024 * 1024  # 16 MiB matching usage_reader bounds


def _read_file_bounded(path: Path, max_bytes: int, label: str) -> bytes:
    st = path.lstat()
    if st.st_size > max_bytes:
        raise ValueError(f"{label} exceeds byte budget ({st.st_size} > {max_bytes}): {path}")
    with path.open("rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"{label} exceeds byte budget (> {max_bytes}): {path}")
    return data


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


def _is_journal_segment_name(name: str) -> bool:
    return name == HEAD_SEGMENT or segment_number(name) is not None


def _parse_origin_bytes(raw: bytes | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _parse_usage_evidence_bytes(raw: bytes | None) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return []
    records = payload.get("records")
    if not isinstance(records, list):
        return []
    by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in records:
        if isinstance(rec, dict) and isinstance(rec.get("source"), str):
            by_source[rec["source"]].append(rec)
    if by_source.get("session-store"):
        return by_source["session-store"]
    return by_source.get("transcript", [])


def _read_sidecars_presence(
    ref: sessions.SessionRef,
) -> tuple[dict[str, str], bool, dict[str, Any], bool]:
    """Return ``(workspace, has_ws_sidecar, origin, has_org_sidecar)`` without decompression."""
    if ref.kind == "live":
        return (
            sessions.read_workspace(ref),
            True,
            dict(sessions.read_origin(ref)),
            True,
        )
    ws_sc = ref._sidecar("workspace.yaml")
    has_ws = ws_sc is not None and ws_sc.is_file()
    workspace = (
        sessions.parse_workspace_text(
            _read_file_bounded(ws_sc, _MAX_META_SIDECAR_BYTES, "workspace.yaml").decode(
                "utf-8", errors="replace"
            )
        )
        if has_ws and ws_sc is not None
        else {}
    )
    org_sc = ref._sidecar("origin.json")
    has_org = org_sc is not None and org_sc.is_file()
    origin = (
        _parse_origin_bytes(_read_file_bounded(org_sc, _MAX_META_SIDECAR_BYTES, "origin.json"))
        if has_org and org_sc is not None
        else {}
    )
    return workspace, has_ws, origin, has_org


def _stage_archive_selected(
    archive: Path,
    dest_dir: Path,
    session_id: str,
    *,
    include_meta: bool,
    wrapper_prefix: str | None = None,
) -> tuple[str, Path, dict[str, Path]]:
    """Run ONE strict bounded codec pass staging journal files (and optional metadata).

    Returns ``(resolved_wrapper_prefix, journal_dir, staged_logical_paths)``.
    Uses :meth:`Codec.stage_members_bounded` so ``TarGzCodec`` applies
    ``BoundedTarInfo``, duplicate/noncanonical/sparse/extended-header/trailer
    validation and ``ZipCodec`` applies central-directory preflight and exact
    size validation.
    """
    codec = sessions.codec_for_archive(archive)
    wrap_candidate = f"{session_id}/"

    def _want_logical(logical: str) -> bool:
        return _is_journal_segment_name(logical) or (
            include_meta and logical in _ARCHIVE_META_NAMES
        )

    def _mapper(member: str) -> str | None:
        if wrapper_prefix is not None:
            if wrapper_prefix:
                if not member.startswith(wrapper_prefix):
                    return None
                logical = member[len(wrapper_prefix) :]
                return f"wrapped/{logical}" if _want_logical(logical) else None
            return f"root/{member}" if _want_logical(member) else None
        # Layout not yet known: capture root and <id>/ candidates into disjoint subdirs
        # so canonical layout never reads nested attachment files.
        if "/" not in member and _want_logical(member):
            return f"root/{member}"
        if member.startswith(wrap_candidate):
            logical = member[len(wrap_candidate) :]
            if "/" not in logical and _want_logical(logical):
                return f"wrapped/{logical}"
        return None

    all_members, raw_staged = codec.stage_members_bounded(
        archive, dest_dir, _mapper, max_bytes=MAX_ARCHIVE_BYTES
    )

    resolved = (
        wrapper_prefix
        if wrapper_prefix is not None
        else detect_archive_wrapper_prefix(all_members, session_id)
    )
    chosen_subdir = dest_dir / ("wrapped" if resolved else "root")
    staged_logical: dict[str, Path] = {}
    for member, path in raw_staged.items():
        if resolved:
            if member.startswith(resolved):
                staged_logical[member[len(resolved) :]] = path
        elif "/" not in member:
            staged_logical[member] = path
    return resolved, chosen_subdir, staged_logical


def _zip_read_member_bounded(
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


def _zip_segment_opener(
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


def audit_archive_single_pass(
    archive: Path, session_id: str
) -> tuple[dict[str, ArchiveMemberDigest], str, JournalChainStatus]:
    """Compute member digests, wrapper prefix, and journal-chain status in ONE pass.

    - ZIP: opens the archive once, validates ``_zip_members`` once, digests all
      members, and inspects the journal chain on the same open ``ZipFile``.
    - TAR.GZ: runs one bounded TAR pass that digests all members while staging
      root/wrapped journal segments to a temporary directory for chain inspection.
    - Other codecs: falls back to ``member_digests`` + bounded chain inspection.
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
            chain = inspect_journal_chain(_zip_segment_opener(zf, members, wrap_prefix))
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
                if "/" not in tname and _is_journal_segment_name(tname):
                    probe = StreamingPrefixProbe()
                    probe_target = (root_prefixes, tname)
                elif tname.startswith(wrap_candidate):
                    logical = tname[len(wrap_candidate) :]
                    if "/" not in logical and _is_journal_segment_name(logical):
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

    digests = codec.member_digests(archive)
    wrap_prefix = detect_archive_wrapper_prefix(digests.keys(), session_id)
    chain = inspect_archive_journal_chain_bounded(
        archive, session_id=session_id, wrapper_prefix=wrap_prefix
    )
    return digests, wrap_prefix, chain


def inspect_archive_journal_chain_bounded(
    archive: Path,
    *,
    session_id: str | None = None,
    wrapper_prefix: str = "",
) -> JournalChainStatus:
    """Inspect an archive's journal chain with bounded memory via strict codec staging."""
    codec = sessions.codec_for_archive(archive)
    if codec.name == "zip":
        with _open_zip(archive) as zf:
            members = _zip_members(zf)
            return inspect_journal_chain(_zip_segment_opener(zf, members, wrapper_prefix))

    head_member = f"{wrapper_prefix}{HEAD_SEGMENT}"
    with codec.open_member(archive, head_member) as raw:
        if raw is None:
            return JournalChainStatus(segments=())
        with io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="\n") as text:
            first_prev, first_invalid, declared, _, first_oversized, first_unclassified, _ = (
                _read_prefix_status(text)
            )
    if first_invalid is not None:
        return JournalChainStatus(
            segments=(HEAD_SEGMENT,),
            invalid_predecessor=first_invalid,
            declared_rotation=True,
            prefix_oversized=first_oversized,
            prefix_unclassified=first_unclassified,
        )
    if not declared or first_prev is None:
        return JournalChainStatus(
            segments=(HEAD_SEGMENT,),
            declared_rotation=False,
            prefix_oversized=first_oversized,
            prefix_unclassified=first_unclassified,
        )

    sid = session_id or sessions.archive_stem(archive) or archive.stem
    tmp_dir = Path(tempfile.mkdtemp(prefix="agentlog-jchain-"))
    try:
        _, journal_dir, _ = _stage_archive_selected(
            archive, tmp_dir, sid, include_meta=False, wrapper_prefix=wrapper_prefix
        )
        return inspect_journal_chain(live_segment_opener(journal_dir))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _archive_wrapper_prefix(ref: sessions.SessionRef) -> str:
    if not ref.is_archive:
        return ""
    codec = sessions.codec_for_archive(ref.path)
    return detect_archive_wrapper_prefix(codec.list_members(ref.path), ref.id)


def read_member_compat(
    ref: sessions.SessionRef,
    member: str,
    *,
    wrapper_prefix: str | None = None,
    max_bytes: int | None = None,
) -> bytes | None:
    """Read *member* from *ref*, honoring sidecars and validated ``<id>/`` wrappers."""
    limit = (
        max_bytes
        if max_bytes is not None
        else (
            _MAX_USAGE_EVIDENCE_BYTES
            if member == "usage-evidence.json"
            else _MAX_META_SIDECAR_BYTES
            if member in ("workspace.yaml", "origin.json")
            else None
        )
    )
    if ref.kind == "live":
        p = ref.path / member
        if not p.is_file():
            return None
        return _read_file_bounded(p, limit, member) if limit is not None else p.read_bytes()
    sidecar = ref._sidecar(member)
    if sidecar is not None and sidecar.is_file():
        return (
            _read_file_bounded(sidecar, limit, member)
            if limit is not None
            else sidecar.read_bytes()
        )
    codec = sessions.codec_for_archive(ref.path)
    target = f"{wrapper_prefix}{member}" if wrapper_prefix is not None else member
    if limit is not None:
        raw = codec.read_member_bounded(ref.path, target, max_bytes=limit)
    else:
        raw = codec.read_member(ref.path, target)
    if raw is not None or wrapper_prefix is not None:
        return raw
    prefix = _archive_wrapper_prefix(ref)
    if not prefix:
        return None
    wrapped_target = f"{prefix}{member}"
    if limit is not None:
        return codec.read_member_bounded(ref.path, wrapped_target, max_bytes=limit)
    return codec.read_member(ref.path, wrapped_target)


def read_usage_evidence_fallback(
    ref: sessions.SessionRef, *, wrapper_prefix: str | None = None
) -> list[dict[str, Any]]:
    return _parse_usage_evidence_bytes(
        read_member_compat(ref, "usage-evidence.json", wrapper_prefix=wrapper_prefix)
    )


@dataclass
class PreparedAnalyticsSession:
    """Pre-resolved metadata, single-pass event stream, and usage-evidence reader."""

    workspace: dict[str, str]
    origin: dict[str, Any]
    wrapper_prefix: str
    chain_status_sink: list[JournalChainStatus]
    _lines_factory: Any
    _usage_evidence_path: Path | None
    _ref: sessions.SessionRef
    _usage_evidence_loader: Callable[[], list[dict[str, Any]]] | None = None

    def iter_lines(self) -> Iterator[str]:
        return self._lines_factory()  # type: ignore[no-any-return]

    def read_usage_evidence(self) -> list[dict[str, Any]]:
        if self._usage_evidence_loader is not None:
            return self._usage_evidence_loader()
        if self._usage_evidence_path is not None:
            if self._usage_evidence_path.is_file():
                return _parse_usage_evidence_bytes(
                    _read_file_bounded(
                        self._usage_evidence_path,
                        _MAX_USAGE_EVIDENCE_BYTES,
                        "usage-evidence.json",
                    )
                )
            return []
        return read_usage_evidence_fallback(self._ref, wrapper_prefix=self.wrapper_prefix)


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
) -> Iterator[BinaryIO | None]:
    """Stream *member* lazily while enforcing the codec's full TAR budgets and checks.

    Callers that switch to a separate pass (for example, detecting a rotated
    journal head and switching to full chain staging) append to
    *abandon_signal* before closing the context so this helper exits
    immediately without draining the remaining TAR stream.
    """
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
            with source:
                copied = _copy_and_digest(source, None, info.size, digest=False)
            if copied.size != info.size:
                raise ValueError(f"truncated session archive member: {info.name!r}")
            total += copied.size
        _check_tar_trailer(tar)
    if not yielded:
        yield None


def _tar_looks_wrapped_fast(archive: Path, session_id: str) -> bool:
    """Peek only the first non-root TAR header under the codec's byte/header budgets.

    Recognizes both explicit ``<id>`` / ``<id>/`` directory headers and
    ``<id>/<member>`` file headers so wrapped ``.tar.gz`` archives with both
    metadata sidecars go directly to single-pass bounded staging.
    """
    codec = sessions.codec_for_archive(archive)
    if not isinstance(codec, TarGzCodec):
        return False
    first_name = peek_tar_first_member_name(archive)
    if first_name is None:
        return False
    cleaned = first_name.replace("\\", "/").lstrip("./").rstrip("/")
    return cleaned == session_id or cleaned.startswith(f"{session_id}/")


@contextmanager
def open_analytics_session(
    ref: sessions.SessionRef,
    *,
    since_cutoff_epoch: float | None = None,
) -> Iterator[PreparedAnalyticsSession]:
    """Prepare metadata and bounded event replay for *ref* in minimal archive passes.

    Scan counts:
    - Live session: 0 archive scans (direct file streaming).
    - ZIP archive (canonical or wrapped, with or without sidecars, rotated or not):
      1 central-directory scan and 1 open handle, zero temp staging.
    - Canonical ``.tar.gz`` with both sidecars (non-rotated): 1 bounded header
      peek + 1 lazy stream pass.
    - Canonical ``.tar.gz`` missing either sidecar, or any wrapped ``.tar.gz``:
      1 strict bounded pass staging journals and missing metadata simultaneously.
    """
    chain_sink: list[JournalChainStatus] = []
    workspace, has_ws, origin, has_org = _read_sidecars_presence(ref)

    if ref.kind == "live":
        def _live_lines() -> Iterator[str]:
            yield from iter_events_lines(
                ref, since_cutoff_epoch=since_cutoff_epoch, chain_status_sink=chain_sink
            )

        yield PreparedAnalyticsSession(
            workspace=workspace,
            origin=origin,
            wrapper_prefix="",
            chain_status_sink=chain_sink,
            _lines_factory=_live_lines,
            _usage_evidence_path=None,
            _ref=ref,
        )
        return

    codec = sessions.codec_for_archive(ref.path)
    if codec.name == "zip":
        with _open_zip(ref.path) as zf:
            members = _zip_members(zf)
            resolved_wrap = detect_archive_wrapper_prefix(members.keys(), ref.id)
            if not has_ws:
                ws_raw = _zip_read_member_bounded(
                    zf,
                    members,
                    f"{resolved_wrap}workspace.yaml",
                    max_bytes=_MAX_META_SIDECAR_BYTES,
                )
                if ws_raw is not None:
                    workspace = sessions.parse_workspace_text(
                        ws_raw.decode("utf-8", errors="replace")
                    )
            if not has_org:
                org_raw = _zip_read_member_bounded(
                    zf,
                    members,
                    f"{resolved_wrap}origin.json",
                    max_bytes=_MAX_META_SIDECAR_BYTES,
                )
                if org_raw is not None:
                    origin = _parse_origin_bytes(org_raw)

            def _zip_lines() -> Iterator[str]:
                yield from iter_history_lines_with_status(
                    _zip_segment_opener(zf, members, resolved_wrap),
                    chain_sink,
                )

            def _zip_usage_evidence() -> list[dict[str, Any]]:
                ue_sidecar = ref._sidecar("usage-evidence.json")
                if ue_sidecar is not None and ue_sidecar.is_file():
                    return _parse_usage_evidence_bytes(
                        _read_file_bounded(
                            ue_sidecar, _MAX_USAGE_EVIDENCE_BYTES, "usage-evidence.json"
                        )
                    )
                ue_raw = _zip_read_member_bounded(
                    zf,
                    members,
                    f"{resolved_wrap}usage-evidence.json",
                    max_bytes=_MAX_USAGE_EVIDENCE_BYTES,
                )
                return _parse_usage_evidence_bytes(ue_raw)

            yield PreparedAnalyticsSession(
                workspace=workspace,
                origin=origin,
                wrapper_prefix=resolved_wrap,
                chain_status_sink=chain_sink,
                _lines_factory=_zip_lines,
                _usage_evidence_path=None,
                _ref=ref,
                _usage_evidence_loader=_zip_usage_evidence,
            )
            return

    # Fast path when both sidecars exist AND TAR archive is not wrapped: stream canonical head.
    if has_ws and has_org and not _tar_looks_wrapped_fast(ref.path, ref.id):
        wrap_sink: list[str] = []

        def _fast_archive_lines() -> Iterator[str]:
            try:
                yield from iter_events_lines(
                    ref,
                    since_cutoff_epoch=since_cutoff_epoch,
                    chain_status_sink=chain_sink,
                    wrapper_prefix_sink=wrap_sink,
                )
            finally:
                if wrap_sink:
                    prepared.wrapper_prefix = wrap_sink[-1]

        prepared = PreparedAnalyticsSession(
            workspace=workspace,
            origin=origin,
            wrapper_prefix="",
            chain_status_sink=chain_sink,
            _lines_factory=_fast_archive_lines,
            _usage_evidence_path=None,
            _ref=ref,
        )
        yield prepared
        return

    # Missing at least one sidecar OR wrapped archive: run ONE strict bounded
    # pass for layout, missing metadata, usage-evidence fallback, and journals.
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"agentlog-prep-{ref.id}-"))
    try:
        resolved_wrap, journal_dir, staged = _stage_archive_selected(
            ref.path, tmp_dir, ref.id, include_meta=True, wrapper_prefix=None
        )
        if not has_ws and "workspace.yaml" in staged:
            ws_bytes = _read_file_bounded(
                staged["workspace.yaml"], _MAX_META_SIDECAR_BYTES, "workspace.yaml"
            )
            workspace = sessions.parse_workspace_text(ws_bytes.decode("utf-8", errors="replace"))
        if not has_org and "origin.json" in staged:
            org_bytes = _read_file_bounded(
                staged["origin.json"], _MAX_META_SIDECAR_BYTES, "origin.json"
            )
            origin = _parse_origin_bytes(org_bytes)
        ue_path = staged.get("usage-evidence.json")

        def _staged_lines() -> Iterator[str]:
            if not journal_dir.is_dir():
                chain_sink.append(JournalChainStatus(segments=()))
                return
            yield from iter_history_lines_with_status(
                live_segment_opener(journal_dir), chain_sink
            )

        yield PreparedAnalyticsSession(
            workspace=workspace,
            origin=origin,
            wrapper_prefix=resolved_wrap,
            chain_status_sink=chain_sink,
            _lines_factory=_staged_lines,
            _usage_evidence_path=ue_path or (tmp_dir / "__absent_usage_evidence__"),
            _ref=ref,
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def iter_events_lines(
    ref: sessions.SessionRef,
    *,
    since_cutoff_epoch: float | None = None,
    chain_status_sink: list[Any] | None = None,
    wrapper_prefix_sink: list[str] | None = None,
    known_wrapper_prefix: str | None = None,
) -> Iterator[str]:
    """Stream original history lines for live or archived (canonical/wrapped) sessions."""
    sink: list[JournalChainStatus] = []

    if ref.kind == "live":
        if wrapper_prefix_sink is not None:
            wrapper_prefix_sink.append("")
        base_opener = live_segment_opener(ref.path)
        pruned_names: set[str] = set()

        @contextmanager
        def _live_opener(name: str) -> Iterator[Iterable[str] | None]:
            seg_path = ref.path / name
            if not is_plain_segment(seg_path):
                yield None
                return
            if since_cutoff_epoch is not None and name != HEAD_SEGMENT:
                try:
                    if seg_path.stat().st_mtime < since_cutoff_epoch:
                        pruned_names.add(name)
                        yield None
                        return
                except OSError:
                    yield None
                    return
            with base_opener(name) as lines:
                yield lines

        yield from iter_history_lines_with_status(
            _live_opener,
            sink,
            is_cutoff_pruned=lambda name: name in pruned_names,
        )
        if chain_status_sink is not None and sink:
            chain_status_sink.append(sink[-1])
        return

    codec = sessions.codec_for_archive(ref.path)
    if codec.name == "zip":
        with _open_zip(ref.path) as zf:
            members = _zip_members(zf)
            resolved_wrap = (
                known_wrapper_prefix
                if known_wrapper_prefix is not None
                else detect_archive_wrapper_prefix(members.keys(), ref.id)
            )
            if wrapper_prefix_sink is not None:
                wrapper_prefix_sink.append(resolved_wrap)
            yield from iter_history_lines_with_status(
                _zip_segment_opener(zf, members, resolved_wrap), sink
            )
            if chain_status_sink is not None and sink:
                chain_status_sink.append(sink[-1])
        return

    rotated_prefix: str | None = None
    found_canonical = False
    if known_wrapper_prefix in (None, ""):
        abandon_probe: list[bool] = []
        head_ctx = (
            open_tar_member_bounded(ref.path, HEAD_SEGMENT, abandon_signal=abandon_probe)
            if isinstance(codec, TarGzCodec)
            else codec.open_member(ref.path, HEAD_SEGMENT)
        )
        with head_ctx as raw:
            if raw is not None:
                found_canonical = True
                if wrapper_prefix_sink is not None:
                    wrapper_prefix_sink.append("")
                with io.TextIOWrapper(
                    raw, encoding="utf-8", errors="replace", newline="\n"
                ) as text:
                    (
                        first_prev,
                        first_invalid,
                        declared,
                        _,
                        first_oversized,
                        first_unclassified,
                        pending,
                    ) = _read_prefix_status(
                        text, capture_pending=True, full_checkpoint_filter=True
                    )
                    if not declared or first_prev is None:
                        status = JournalChainStatus(
                            segments=(HEAD_SEGMENT,),
                            invalid_predecessor=first_invalid,
                            declared_rotation=declared,
                            prefix_oversized=first_oversized,
                            prefix_unclassified=first_unclassified,
                        )
                        if chain_status_sink is not None:
                            chain_status_sink.append(status)
                        yield from pending
                        yield from text
                        return
                    abandon_probe.append(True)
                    rotated_prefix = ""

    # Either canonical head is rotated OR canonical head is absent (possibly wrapped):
    # run ONE strict bounded pass via stage_members_bounded.
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"agentlog-rot-{ref.id}-"))
    try:
        resolved_wrap, journal_dir, _ = _stage_archive_selected(
            ref.path,
            tmp_dir,
            ref.id,
            include_meta=False,
            wrapper_prefix=rotated_prefix if found_canonical else known_wrapper_prefix,
        )
        if wrapper_prefix_sink is not None and not found_canonical:
            wrapper_prefix_sink.append(resolved_wrap)
        if not journal_dir.is_dir():
            if chain_status_sink is not None:
                chain_status_sink.append(JournalChainStatus(segments=()))
            return
        yield from iter_history_lines_with_status(live_segment_opener(journal_dir), sink)
        if chain_status_sink is not None and sink:
            chain_status_sink.append(sink[-1])
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def build_session_provenance(
    ref: sessions.SessionRef,
    *,
    accounting_source: str,
    source_layout: str | None = None,
    venue_kind: str | None = None,
    chain_status: JournalChainStatus | None = None,
    wrapper_prefix: str | None = None,
) -> dict[str, Any]:
    """Assemble the content-free provenance block for a session analytics record."""
    archive_codec: str | None = None
    if ref.is_archive:
        try:
            archive_codec = sessions.codec_for_archive(ref.path).name
        except ValueError:
            archive_codec = None

    if chain_status is None:
        if ref.kind == "live":
            chain_status = inspect_journal_chain(live_segment_opener(ref.path))
        else:
            resolved_wrap = (
                wrapper_prefix if wrapper_prefix is not None else _archive_wrapper_prefix(ref)
            )
            chain_status = inspect_archive_journal_chain_bounded(
                ref.path, session_id=ref.id, wrapper_prefix=resolved_wrap
            )

    effective_layout = source_layout or "unknown"
    effective_venue = venue_kind or (
        "codespace"
        if effective_layout == "codespace"
        else "container"
        if effective_layout == "container"
        else "machine"
        if effective_layout == "state-root"
        else "unknown"
    )
    return {
        "storage_kind": ref.kind,
        "archive_codec": archive_codec,
        "source_layout": effective_layout,
        "venue_kind": effective_venue,
        "journal_segments": chain_status.segment_count,
        "journal_rotated": chain_status.declared_rotation,
        "journal_cutoff_pruned": chain_status.cutoff_pruned,
        "journal_prefix_oversized": chain_status.prefix_oversized,
        "missing_journal_predecessor": chain_status.missing_predecessor,
        "invalid_journal_predecessor": chain_status.invalid_predecessor,
        "journal_limit_exceeded": chain_status.limit_exceeded,
        "journal_chain_complete": chain_status.complete,
        "schema_era": _SCHEMA_ERA_BY_SOURCE.get(accounting_source, "unknown"),
    }
