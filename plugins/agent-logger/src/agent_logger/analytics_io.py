"""Bounded-memory session event streaming, single-pass archive staging, and provenance."""

from __future__ import annotations

import io
import json
import shutil
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_logger import analytics_archive_io as _aio
from agent_logger import sessions
from agent_logger.analytics_archive_io import (
    audit_archive_single_pass as audit_archive_single_pass,
)
from agent_logger.analytics_archive_io import (
    detect_archive_wrapper_prefix as detect_archive_wrapper_prefix,
)
from agent_logger.analytics_archive_io import (
    open_tar_member_bounded as open_tar_member_bounded,
)
from agent_logger.analytics_archive_io import (
    peek_tar_first_member_name as peek_tar_first_member_name,
)
from agent_logger.journal_chain import (
    HEAD_SEGMENT,
    JournalChainStatus,
    _read_prefix_status,
    inspect_journal_chain,
    is_plain_segment,
    iter_history_lines_with_status,
    live_segment_opener,
    segment_number,
)
from agent_logger.session_codecs import (
    MAX_ARCHIVE_BYTES,
    Codec,
    TarGzCodec,
    _open_zip,
    _zip_members,
)

_MAX_META_SIDECAR_BYTES = _aio.MAX_META_SIDECAR_BYTES
_MAX_USAGE_EVIDENCE_BYTES = _aio.MAX_USAGE_EVIDENCE_BYTES
_META_MEMBER_LIMITS = _aio.META_MEMBER_LIMITS
_is_journal_segment_name = _aio.is_journal_segment_name
_read_tar_metadata_single_pass = _aio.read_tar_metadata_single_pass
_zip_read_member_bounded = _aio.zip_read_member_bounded
_zip_segment_opener = _aio.zip_segment_opener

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


def _read_file_bounded(path: Path, max_bytes: int, label: str) -> bytes:
    st = path.lstat()
    if st.st_size > max_bytes:
        raise ValueError(f"{label} exceeds byte budget ({st.st_size} > {max_bytes}): {path}")
    with path.open("rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"{label} exceeds byte budget (> {max_bytes}): {path}")
    return data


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
    except (json.JSONDecodeError, UnicodeDecodeError):
        return []
    if not isinstance(payload, dict):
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


def _codec_supports_bounded_staging(codec: Codec) -> bool:
    return type(codec).stage_members_bounded is not Codec.stage_members_bounded


def _codec_supports_bounded_reads(codec: Codec) -> bool:
    return type(codec).read_member_bounded is not Codec.read_member_bounded


def _stage_archive_selected(
    archive: Path,
    dest_dir: Path,
    session_id: str,
    *,
    include_meta: bool,
    wanted_meta: frozenset[str] | None = None,
    wrapper_prefix: str | None = None,
) -> tuple[str, Path, dict[str, Path], dict[str, str]]:
    """Run ONE strict bounded codec pass staging journal files and unshadowed metadata.

    Returns ``(resolved_wrap, journal_dir, staged_logical, oversized_logical)``.
    Over-limit metadata candidates are recorded by layout without staging any
    bytes, so non-selected layout attachments never fail analytics and fallback-
    only members (``usage-evidence.json``) fail only if fallback accounting runs.
    Read-only custom codecs that do not implement ``stage_members_bounded`` stay
    on the existing ``list_members`` / ``open_member`` reader contract.
    """
    codec = sessions.codec_for_archive(archive)
    wrap_candidate = f"{session_id}/"
    active_meta = (
        wanted_meta
        if wanted_meta is not None
        else (_ARCHIVE_META_NAMES if include_meta else frozenset())
    )

    def _want_logical(logical: str) -> bool:
        return _is_journal_segment_name(logical) or logical in active_meta

    def _mapper(member: str) -> str | None:
        if wrapper_prefix is not None:
            if wrapper_prefix:
                if not member.startswith(wrapper_prefix):
                    return None
                logical = member[len(wrapper_prefix) :]
                return f"wrapped/{logical}" if _want_logical(logical) else None
            return f"root/{member}" if _want_logical(member) else None
        if "/" not in member and _want_logical(member):
            return f"root/{member}"
        if member.startswith(wrap_candidate):
            logical = member[len(wrap_candidate) :]
            if "/" not in logical and _want_logical(logical):
                return f"wrapped/{logical}"
        return None

    def _member_limit(member: str) -> int | None:
        if "/" not in member:
            return _META_MEMBER_LIMITS.get(member)
        if member.startswith(wrap_candidate):
            logical = member[len(wrap_candidate) :]
            if "/" not in logical:
                return _META_MEMBER_LIMITS.get(logical)
        return None

    oversized_raw: dict[str, str] = {}

    def _record_oversized(name: str, size: int, limit: int) -> None:
        oversized_raw[name] = (
            f"session archive member {name!r} exceeds byte budget ({size} > {limit})"
        )

    if _codec_supports_bounded_staging(codec):
        all_members, raw_staged = codec.stage_members_bounded(
            archive,
            dest_dir,
            _mapper,
            max_bytes=MAX_ARCHIVE_BYTES,
            member_limits=_member_limit,
            on_oversized=_record_oversized,
        )
    else:
        all_members = codec.list_members(archive)
        raw_staged = {}
        total_bytes = 0
        for member in all_members:
            mapped = _mapper(member)
            if mapped is None:
                continue
            mlimit = _member_limit(member)
            out_path = dest_dir / mapped
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with codec.open_member(archive, member) as src:
                if src is None:
                    continue
                written = 0
                exceeded = False
                with out_path.open("wb") as dst:
                    while chunk := src.read(1024 * 1024):
                        written += len(chunk)
                        total_bytes += len(chunk)
                        if mlimit is not None and written > mlimit:
                            _record_oversized(member, written, mlimit)
                            exceeded = True
                            break
                        if total_bytes > MAX_ARCHIVE_BYTES:
                            raise ValueError("session archive exceeds staging byte budget")
                        dst.write(chunk)
                if exceeded:
                    out_path.unlink(missing_ok=True)
                    continue
            raw_staged[member] = out_path

    resolved = (
        wrapper_prefix
        if wrapper_prefix is not None
        else detect_archive_wrapper_prefix(all_members, session_id)
    )
    chosen_subdir = dest_dir / ("wrapped" if resolved else "root")
    staged_logical: dict[str, Path] = {}
    oversized_logical: dict[str, str] = {}
    for member, path in raw_staged.items():
        if resolved:
            if member.startswith(resolved):
                staged_logical[member[len(resolved) :]] = path
        elif "/" not in member:
            staged_logical[member] = path
    for member, msg in oversized_raw.items():
        if resolved:
            if member.startswith(resolved):
                oversized_logical[member[len(resolved) :]] = msg
        elif "/" not in member:
            oversized_logical[member] = msg
    return resolved, chosen_subdir, staged_logical, oversized_logical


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
        _, journal_dir, _, _ = _stage_archive_selected(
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
    if limit is not None and _codec_supports_bounded_reads(codec):
        raw = codec.read_member_bounded(ref.path, target, max_bytes=limit)
    else:
        raw = codec.read_member(ref.path, target)
        if limit is not None and raw is not None and len(raw) > limit:
            raise ValueError(f"{member} exceeds byte budget (> {limit})")
    if raw is not None or wrapper_prefix is not None:
        return raw
    prefix = _archive_wrapper_prefix(ref)
    if not prefix:
        return None
    wrapped_target = f"{prefix}{member}"
    if limit is not None and _codec_supports_bounded_reads(codec):
        return codec.read_member_bounded(ref.path, wrapped_target, max_bytes=limit)
    raw_w = codec.read_member(ref.path, wrapped_target)
    if limit is not None and raw_w is not None and len(raw_w) > limit:
        raise ValueError(f"{member} exceeds byte budget (> {limit})")
    return raw_w


def read_workspace_and_origin_compat(
    ref: sessions.SessionRef,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Bounded, wrapper-aware ``(workspace, origin)`` lookup for policy and analytics."""
    workspace, has_ws, origin, has_org = _read_sidecars_presence(ref)
    if ref.kind == "live" or (has_ws and has_org):
        return workspace, origin
    codec = sessions.codec_for_archive(ref.path)
    if codec.name == "zip":
        with _open_zip(ref.path) as zf:
            members = _zip_members(zf)
            wrap = detect_archive_wrapper_prefix(members.keys(), ref.id)
            if not has_ws:
                ws_raw = _zip_read_member_bounded(
                    zf, members, f"{wrap}workspace.yaml", max_bytes=_MAX_META_SIDECAR_BYTES
                )
                if ws_raw is not None:
                    workspace = sessions.parse_workspace_text(
                        ws_raw.decode("utf-8", errors="replace")
                    )
            if not has_org:
                org_raw = _zip_read_member_bounded(
                    zf, members, f"{wrap}origin.json", max_bytes=_MAX_META_SIDECAR_BYTES
                )
                if org_raw is not None:
                    origin = _parse_origin_bytes(org_raw)
        return workspace, origin
    if isinstance(codec, TarGzCodec):
        wanted = frozenset(
            m
            for m, present in (("workspace.yaml", has_ws), ("origin.json", has_org))
            if not present
        )
        tar_meta = _read_tar_metadata_single_pass(ref.path, ref.id, wanted)
        if not has_ws and "workspace.yaml" in tar_meta:
            workspace = sessions.parse_workspace_text(
                tar_meta["workspace.yaml"].decode("utf-8", errors="replace")
            )
        if not has_org and "origin.json" in tar_meta:
            origin = _parse_origin_bytes(tar_meta["origin.json"])
        return workspace, origin
    if not has_ws:
        ws_raw = read_member_compat(ref, "workspace.yaml", max_bytes=_MAX_META_SIDECAR_BYTES)
        if ws_raw is not None:
            workspace = sessions.parse_workspace_text(ws_raw.decode("utf-8", errors="replace"))
    if not has_org:
        org_raw = read_member_compat(ref, "origin.json", max_bytes=_MAX_META_SIDECAR_BYTES)
        if org_raw is not None:
            origin = _parse_origin_bytes(org_raw)
    return workspace, origin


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


def _tar_needs_staging_fast(archive: Path, session_id: str) -> bool:
    """Peek only the first non-root TAR header under the codec's byte/header budgets.

    Returns ``True`` when the first entry indicates a ``<id>/`` wrapper
    (directory or file header) OR a rotated segment (e.g. ``events.1.jsonl``,
    which ``TarGzCodec.archive_dir`` writes before ``events.jsonl``), routing
    straight to single-pass bounded staging without redundant decompression.
    """
    codec = sessions.codec_for_archive(archive)
    if not isinstance(codec, TarGzCodec):
        return False
    first_name = peek_tar_first_member_name(archive)
    if first_name is None:
        return False
    cleaned = first_name.replace("\\", "/").lstrip("./").rstrip("/")
    return (
        cleaned == session_id
        or cleaned.startswith(f"{session_id}/")
        or ("/" not in cleaned and segment_number(cleaned) is not None)
    )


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

    # Streaming path for canonical unrotated TARs (even when optional sidecars
    # like origin.json or workspace.yaml are absent) and custom read-only codecs
    # that do not implement bounded staging: zero temp-disk writes!
    if (
        isinstance(codec, TarGzCodec) and not _tar_needs_staging_fast(ref.path, ref.id)
    ) or not _codec_supports_bounded_staging(codec):
        if not isinstance(codec, TarGzCodec) and (not has_ws or not has_org):
            workspace, origin = read_workspace_and_origin_compat(ref)
        wrap_sink: list[str] = []
        ue_sidecar = ref._sidecar("usage-evidence.json")
        has_ue_sidecar = ue_sidecar is not None and ue_sidecar.is_file()
        meta_captured: dict[str, bytes | None] = {}
        if isinstance(codec, TarGzCodec):
            if not has_ws:
                meta_captured["workspace.yaml"] = None
            if not has_org:
                meta_captured["origin.json"] = None
            if not has_ue_sidecar:
                meta_captured["usage-evidence.json"] = None
        meta_done: list[bool] = []
        ue_errors: dict[str, str] = {}

        def _fast_archive_lines() -> Iterator[str]:
            try:
                yield from iter_events_lines(
                    ref,
                    since_cutoff_epoch=since_cutoff_epoch,
                    chain_status_sink=chain_sink,
                    wrapper_prefix_sink=wrap_sink,
                    meta_sink=meta_captured if meta_captured else None,
                    meta_done_sink=meta_done,
                    usage_evidence_error_sink=None if has_ue_sidecar else ue_errors,
                )
            finally:
                if wrap_sink:
                    prepared.wrapper_prefix = wrap_sink[-1]
                if not has_ws and (ws_b := meta_captured.get("workspace.yaml")) is not None:
                    prepared.workspace = sessions.parse_workspace_text(
                        ws_b.decode("utf-8", errors="replace")
                    )
                if not has_org and (org_b := meta_captured.get("origin.json")) is not None:
                    prepared.origin = _parse_origin_bytes(org_b)

        def _fast_usage_evidence() -> list[dict[str, Any]]:
            if has_ue_sidecar and ue_sidecar is not None:
                return _parse_usage_evidence_bytes(
                    _read_file_bounded(
                        ue_sidecar, _MAX_USAGE_EVIDENCE_BYTES, "usage-evidence.json"
                    )
                )
            if "usage-evidence.json" in ue_errors:
                raise ValueError(ue_errors["usage-evidence.json"])
            if meta_done and "usage-evidence.json" in meta_captured:
                return _parse_usage_evidence_bytes(meta_captured["usage-evidence.json"])
            return read_usage_evidence_fallback(ref, wrapper_prefix=prepared.wrapper_prefix)

        prepared = PreparedAnalyticsSession(
            workspace=workspace,
            origin=origin,
            wrapper_prefix="",
            chain_status_sink=chain_sink,
            _lines_factory=_fast_archive_lines,
            _usage_evidence_path=None,
            _ref=ref,
            _usage_evidence_loader=_fast_usage_evidence,
        )
        yield prepared
        return

    # Missing at least one sidecar OR wrapped/rotated TAR archive: run ONE strict
    # bounded pass staging journals and unshadowed metadata under per-layout limits.
    ue_sidecar = ref._sidecar("usage-evidence.json")
    has_ue = ue_sidecar is not None and ue_sidecar.is_file()
    wanted_meta = frozenset(
        name
        for name, present in (
            ("workspace.yaml", has_ws),
            ("origin.json", has_org),
            ("usage-evidence.json", has_ue),
        )
        if not present
    )
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"agentlog-prep-{ref.id}-"))
    try:
        resolved_wrap, journal_dir, staged, oversized_meta = _stage_archive_selected(
            ref.path,
            tmp_dir,
            ref.id,
            include_meta=bool(wanted_meta),
            wanted_meta=wanted_meta,
            wrapper_prefix=None,
        )
        if not has_ws:
            if "workspace.yaml" in oversized_meta:
                raise ValueError(oversized_meta["workspace.yaml"])
            if "workspace.yaml" in staged:
                ws_bytes = _read_file_bounded(
                    staged["workspace.yaml"], _MAX_META_SIDECAR_BYTES, "workspace.yaml"
                )
                workspace = sessions.parse_workspace_text(
                    ws_bytes.decode("utf-8", errors="replace")
                )
        if not has_org:
            if "origin.json" in oversized_meta:
                raise ValueError(oversized_meta["origin.json"])
            if "origin.json" in staged:
                org_bytes = _read_file_bounded(
                    staged["origin.json"], _MAX_META_SIDECAR_BYTES, "origin.json"
                )
                origin = _parse_origin_bytes(org_bytes)
        ue_path = staged.get("usage-evidence.json")
        ue_oversized_err = oversized_meta.get("usage-evidence.json")

        def _staged_lines() -> Iterator[str]:
            if not journal_dir.is_dir():
                chain_sink.append(JournalChainStatus(segments=()))
                return
            yield from iter_history_lines_with_status(
                live_segment_opener(journal_dir), chain_sink
            )

        def _staged_usage_evidence() -> list[dict[str, Any]]:
            if has_ue and ue_sidecar is not None:
                return _parse_usage_evidence_bytes(
                    _read_file_bounded(
                        ue_sidecar, _MAX_USAGE_EVIDENCE_BYTES, "usage-evidence.json"
                    )
                )
            if ue_oversized_err is not None:
                raise ValueError(ue_oversized_err)
            if ue_path is not None and ue_path.is_file():
                return _parse_usage_evidence_bytes(
                    _read_file_bounded(
                        ue_path, _MAX_USAGE_EVIDENCE_BYTES, "usage-evidence.json"
                    )
                )
            return []

        yield PreparedAnalyticsSession(
            workspace=workspace,
            origin=origin,
            wrapper_prefix=resolved_wrap,
            chain_status_sink=chain_sink,
            _lines_factory=_staged_lines,
            _usage_evidence_path=ue_path,
            _ref=ref,
            _usage_evidence_loader=_staged_usage_evidence,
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
    meta_sink: dict[str, bytes | None] | None = None,
    meta_done_sink: list[bool] | None = None,
    usage_evidence_error_sink: dict[str, str] | None = None,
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
    completed_canonical = False
    if known_wrapper_prefix in (None, ""):
        abandon_probe: list[bool] = []
        saw_rotated: list[bool] = []
        capture_meta: dict[str, bytes | None] | None = (
            {k: None for k in meta_sink}
            if (meta_sink is not None and isinstance(codec, TarGzCodec))
            else None
        )
        capture_errs: dict[str, str] | None = (
            {} if (usage_evidence_error_sink is not None and capture_meta is not None) else None
        )
        head_ctx = (
            open_tar_member_bounded(
                ref.path,
                HEAD_SEGMENT,
                abandon_signal=abandon_probe,
                stop_on_rotated=saw_rotated,
                capture_meta=capture_meta,
                capture_errors=capture_errs,
            )
            if isinstance(codec, TarGzCodec)
            else codec.open_member(ref.path, HEAD_SEGMENT)
        )
        with head_ctx as raw:
            if saw_rotated:
                rotated_prefix = ""
                found_canonical = True
                if wrapper_prefix_sink is not None:
                    wrapper_prefix_sink.append("")
            elif raw is not None:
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
                        text,
                        capture_pending=True,
                        full_checkpoint_filter=True,
                        stop_on_valid_link=True,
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
                        if not first_unclassified:
                            yield from pending
                            yield from text
                        completed_canonical = True
                    else:
                        abandon_probe.append(True)
                        rotated_prefix = ""
        if completed_canonical:
            if capture_meta is not None and meta_sink is not None:
                meta_sink.update(capture_meta)
                if meta_done_sink is not None:
                    meta_done_sink.append(True)
            if (
                capture_errs
                and usage_evidence_error_sink is not None
                and "usage-evidence.json" in capture_errs
            ):
                usage_evidence_error_sink["usage-evidence.json"] = capture_errs[
                    "usage-evidence.json"
                ]
            return

    # Either canonical head is rotated OR canonical head is absent (possibly wrapped):
    # run ONE strict bounded pass via stage_members_bounded (capturing unshadowed metadata).
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"agentlog-rot-{ref.id}-"))
    try:
        wanted_meta = frozenset(meta_sink) if meta_sink is not None else frozenset()
        resolved_wrap, journal_dir, staged, oversized_meta = _stage_archive_selected(
            ref.path,
            tmp_dir,
            ref.id,
            include_meta=bool(wanted_meta),
            wanted_meta=wanted_meta,
            wrapper_prefix=rotated_prefix if found_canonical else known_wrapper_prefix,
        )
        for req_name in ("workspace.yaml", "origin.json"):
            if req_name in wanted_meta and req_name in oversized_meta:
                raise ValueError(oversized_meta[req_name])
        if usage_evidence_error_sink is not None and "usage-evidence.json" in oversized_meta:
            usage_evidence_error_sink["usage-evidence.json"] = oversized_meta[
                "usage-evidence.json"
            ]
        if meta_sink is not None:
            for mname in wanted_meta:
                if mname == "usage-evidence.json" and mname in oversized_meta:
                    continue
                mpath = staged.get(mname)
                mlim = _META_MEMBER_LIMITS.get(mname, _MAX_USAGE_EVIDENCE_BYTES)
                meta_sink[mname] = (
                    _read_file_bounded(mpath, mlim, mname)
                    if mpath is not None and mpath.is_file()
                    else None
                )
            if meta_done_sink is not None:
                meta_done_sink.append(True)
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
