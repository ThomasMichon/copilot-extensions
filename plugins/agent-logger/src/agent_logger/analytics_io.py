"""Bounded-memory session event streaming, wrapped-archive compatibility, and provenance."""

from __future__ import annotations

import io
import json
import shutil
import tempfile
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any, cast

from agent_logger import sessions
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
    MAX_ARCHIVE_MEMBER_BYTES,
    MAX_ARCHIVE_MEMBERS,
)

_SCHEMA_ERA_BY_SOURCE: dict[str, str] = {
    "transcript-usage-record": "usage-record",
    "transcript-assistant-usage": "assistant-usage",
    "usage-evidence": "usage-evidence",
    "shutdown-snapshot": "shutdown-snapshot",
    "none": "no-usage",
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


def _is_journal_segment_name(name: str) -> bool:
    return name == HEAD_SEGMENT or segment_number(name) is not None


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
) -> bytes | None:
    """Read *member* from *ref*, reusing *wrapper_prefix* when already resolved.

    Passing ``wrapper_prefix=""`` avoids rescanning a canonical archive when an
    optional member is absent.
    """
    if ref.kind == "live":
        return sessions.read_member(ref, member)
    sidecar = ref._sidecar(member)
    if sidecar is not None and sidecar.is_file():
        return sidecar.read_bytes()
    codec = sessions.codec_for_archive(ref.path)
    if wrapper_prefix is not None:
        return codec.read_member(ref.path, f"{wrapper_prefix}{member}")
    raw = codec.read_member(ref.path, member)
    if raw is not None:
        return raw
    prefix = _archive_wrapper_prefix(ref)
    if not prefix:
        return None
    return codec.read_member(ref.path, f"{prefix}{member}")


def read_sidecar_metadata_fast(ref: sessions.SessionRef) -> tuple[dict[str, str], dict[str, Any]]:
    """Read ``workspace.yaml`` and ``origin.json`` without decompressing an archive."""
    if ref.kind == "live":
        return sessions.read_workspace(ref), dict(sessions.read_origin(ref))
    workspace: dict[str, str] = {}
    origin: dict[str, Any] = {}
    ws_sc = ref._sidecar("workspace.yaml")
    if ws_sc is not None and ws_sc.is_file():
        workspace = sessions.parse_workspace_text(
            ws_sc.read_text(encoding="utf-8", errors="replace")
        )
    org_sc = ref._sidecar("origin.json")
    if org_sc is not None and org_sc.is_file():
        try:
            parsed = json.loads(org_sc.read_text(encoding="utf-8", errors="replace"))
            if isinstance(parsed, dict):
                origin = parsed
        except json.JSONDecodeError:
            origin = {}
    return workspace, origin


def read_archive_metadata_early(
    ref: sessions.SessionRef,
) -> tuple[dict[str, str], dict[str, Any], str | None]:
    """Read ``workspace.yaml`` & ``origin.json`` before event replay without redundant scans.

    When uncompressed sidecars are present (or for live dirs), no archive
    decompression occurs and ``wrapper_prefix`` stays ``None`` so journal
    streaming resolves layout once. When an archive lacks a sidecar, reads
    both canonical and ``<id>/``-wrapped metadata in one bounded pass so
    ``workspace.yaml`` timestamps are available before aggregating events.
    """
    workspace, origin = read_sidecar_metadata_fast(ref)
    if ref.kind == "live" or (workspace and origin):
        return workspace, origin, None

    codec = sessions.codec_for_archive(ref.path)
    prefix = f"{ref.id}/"
    meta_names = {"workspace.yaml", "origin.json"}

    def _want_meta(name: str) -> bool:
        if name in meta_names or name == HEAD_SEGMENT:
            return name in meta_names
        return name.startswith(prefix) and name[len(prefix) :] in meta_names

    try:
        found = codec.read_members_bounded(ref.path, _want_meta, max_bytes=16 * 1024 * 1024)
    except ValueError as exc:
        if "bounded member reads" not in str(exc):
            raise
        found = {}
        for m in ("workspace.yaml", "origin.json"):
            raw = codec.read_member(ref.path, m)
            if raw is not None:
                found[m] = raw
        if not found:
            wrap = _archive_wrapper_prefix(ref)
            if wrap:
                for m in ("workspace.yaml", "origin.json"):
                    raw = codec.read_member(ref.path, f"{wrap}{m}")
                    if raw is not None:
                        found[f"{wrap}{m}"] = raw

    if not workspace:
        ws_raw = found.get("workspace.yaml")
        if ws_raw is None:
            ws_raw = found.get(f"{prefix}workspace.yaml")
        if ws_raw is not None:
            workspace = sessions.parse_workspace_text(ws_raw.decode("utf-8", errors="replace"))
    if not origin:
        org_raw = found.get("origin.json")
        if org_raw is None:
            org_raw = found.get(f"{prefix}origin.json")
        if org_raw is not None:
            try:
                parsed = json.loads(org_raw.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    origin = parsed
            except json.JSONDecodeError:
                origin = {}

    if any(k in meta_names for k in found):
        return workspace, origin, ""
    if any(k.startswith(prefix) for k in found):
        wrap = _archive_wrapper_prefix(ref)
        return workspace, origin, wrap
    return workspace, origin, None


def read_workspace_compat(
    ref: sessions.SessionRef, *, wrapper_prefix: str | None = None
) -> dict[str, str]:
    """Read ``workspace.yaml`` honoring sidecars and legacy wrapped archives."""
    raw = read_member_compat(ref, "workspace.yaml", wrapper_prefix=wrapper_prefix)
    if not raw:
        return {}
    return sessions.parse_workspace_text(raw.decode("utf-8", errors="replace"))


def read_origin_compat(
    ref: sessions.SessionRef, *, wrapper_prefix: str | None = None
) -> dict[str, Any]:
    """Read ``origin.json`` honoring sidecars and legacy wrapped archives."""
    raw = read_member_compat(ref, "origin.json", wrapper_prefix=wrapper_prefix)
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def read_usage_evidence_fallback(
    ref: sessions.SessionRef, *, wrapper_prefix: str | None = None
) -> list[dict[str, Any]]:
    raw = read_member_compat(ref, "usage-evidence.json", wrapper_prefix=wrapper_prefix)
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


def _stage_archive_journals(
    archive: Path,
    dest_dir: Path,
    *,
    wrapper_prefix: str = "",
) -> Path:
    """Stream ONLY journal files to *dest_dir* in ONE bounded pass for both layouts.

    Enforces ``MAX_ARCHIVE_MEMBERS``, ``MAX_ARCHIVE_MEMBER_BYTES``, and
    ``MAX_ARCHIVE_BYTES`` for both canonical and validated ``<id>/``-wrapped
    ``.tar.gz`` and ``.zip`` archives without decompressing the archive once
    per segment or extracting unrelated attachments.
    """
    import gzip
    import tarfile

    from agent_logger.session_codecs import (
        MAX_ARCHIVE_INPUT_BYTES,
        MAX_TAR_CONTAINER_BYTES,
        _LimitedTarDecoded,
        _LimitedTarInput,
        _open_stable_archive,
        _open_zip,
        _validate_member_name,
        _zip_members,
    )

    codec = sessions.codec_for_archive(archive)

    def _logical_journal(raw_name: str) -> str | None:
        norm = _validate_member_name(raw_name)
        if wrapper_prefix:
            if not norm.startswith(wrapper_prefix):
                return None
            stripped = norm[len(wrapper_prefix) :]
        else:
            stripped = norm
        return stripped if _is_journal_segment_name(stripped) else None

    def _copy_bounded(src: Any, out_path: Path, total_so_far: int) -> int:
        written = 0
        with out_path.open("wb") as dst:
            while chunk := src.read(1024 * 1024):
                written += len(chunk)
                total_so_far += len(chunk)
                if written > MAX_ARCHIVE_MEMBER_BYTES or total_so_far > MAX_ARCHIVE_BYTES:
                    raise ValueError("session journal exceeds bounded extraction byte budget")
                dst.write(chunk)
        return total_so_far

    total_bytes = 0
    extracted_count = 0

    if codec.name == "zip":
        with _open_zip(archive) as zf:
            members = _zip_members(zf)
            for name, info in members.items():
                logical = _logical_journal(name)
                if logical is None:
                    continue
                extracted_count += 1
                if extracted_count > MAX_ARCHIVE_MEMBERS:
                    raise ValueError("session journal exceeds member budget")
                with zf.open(info, "r") as src:
                    total_bytes = _copy_bounded(src, dest_dir / logical, total_bytes)
        return dest_dir

    if codec.name == "targz":
        with _open_stable_archive(archive) as raw:
            if raw.seek(0, 2) > MAX_ARCHIVE_INPUT_BYTES:
                raise ValueError("session archive exceeds compressed-input byte budget")
            raw.seek(0)
            with (
                _LimitedTarInput(raw.fileno()) as limited,
                gzip.GzipFile(fileobj=limited, mode="rb") as decoded,
                tarfile.open(
                    fileobj=cast(IO[bytes], _LimitedTarDecoded(decoded)),
                    mode="r|",
                ) as tf,
            ):
                seen_headers = 0
                for member in tf:
                    seen_headers += 1
                    if seen_headers > MAX_ARCHIVE_MEMBERS:
                        raise ValueError("session archive exceeds member budget")
                    if not member.isfile():
                        continue
                    logical = _logical_journal(member.name)
                    if logical is None:
                        continue
                    if member.size < 0 or member.size > MAX_ARCHIVE_MEMBER_BYTES:
                        raise ValueError("session journal member exceeds byte budget")
                    if member.size > MAX_TAR_CONTAINER_BYTES:
                        raise ValueError("session journal member exceeds container budget")
                    extracted_count += 1
                    if extracted_count > MAX_ARCHIVE_MEMBERS:
                        raise ValueError("session journal exceeds member budget")
                    src_stream = tf.extractfile(member)
                    if src_stream is None:
                        continue
                    with src_stream:
                        total_bytes = _copy_bounded(src_stream, dest_dir / logical, total_bytes)
        return dest_dir

    # Fallback for custom third-party codecs
    for member_name in codec.list_members(archive):
        logical = _logical_journal(member_name)
        if logical is None:
            continue
        extracted_count += 1
        if extracted_count > MAX_ARCHIVE_MEMBERS:
            raise ValueError("session journal exceeds member budget")
        with codec.open_member(archive, member_name) as src_stream:
            if src_stream is not None:
                total_bytes = _copy_bounded(src_stream, dest_dir / logical, total_bytes)
    return dest_dir


def inspect_archive_journal_chain_bounded(
    archive: Path,
    *,
    wrapper_prefix: str = "",
) -> JournalChainStatus:
    """Inspect an archive's journal chain with bounded memory (disk-backed on rotation)."""
    codec = sessions.codec_for_archive(archive)
    head_member = f"{wrapper_prefix}{HEAD_SEGMENT}"
    with codec.open_member(archive, head_member) as raw:
        if raw is None:
            return JournalChainStatus(segments=())
        with io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="\n") as text:
            first_prev, first_invalid, declared, _, _ = _read_prefix_status(iter(text))
    if first_invalid is not None:
        return JournalChainStatus(
            segments=(HEAD_SEGMENT,),
            invalid_predecessor=first_invalid,
            declared_rotation=True,
        )
    if not declared or first_prev is None:
        return JournalChainStatus(segments=(HEAD_SEGMENT,), declared_rotation=False)

    tmp_dir = Path(tempfile.mkdtemp(prefix="agentlog-jchain-"))
    try:
        seg_root = _stage_archive_journals(archive, tmp_dir, wrapper_prefix=wrapper_prefix)
        return inspect_journal_chain(live_segment_opener(seg_root))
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
    """Stream original history lines for live or archived (canonical/wrapped) sessions.

    Probes the canonical ``events.jsonl`` head first and reuses the open stream
    directly for non-rotated sessions without rescanning the archive. Records
    the resolved layout prefix (``""`` or ``"<id>/"``) into
    *wrapper_prefix_sink* so metadata/evidence reads reuse one layout decision.
    """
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

    rotated_prefix: str | None = None
    found_canonical = False
    if known_wrapper_prefix in (None, ""):
        with codec.open_member(ref.path, HEAD_SEGMENT) as raw:
            if raw is not None:
                found_canonical = True
                if wrapper_prefix_sink is not None:
                    wrapper_prefix_sink.append("")
                with io.TextIOWrapper(
                    raw, encoding="utf-8", errors="replace", newline="\n"
                ) as text:
                    head_iter = iter(text)
                    first_prev, first_invalid, declared, _, pending = _read_prefix_status(
                        head_iter
                    )
                    if not declared or first_prev is None:
                        status = JournalChainStatus(
                            segments=(HEAD_SEGMENT,),
                            invalid_predecessor=first_invalid,
                            declared_rotation=declared,
                        )
                        if chain_status_sink is not None:
                            chain_status_sink.append(status)
                        yield from pending
                        yield from head_iter
                        return
                    rotated_prefix = ""

    if not found_canonical:
        wrap = (
            known_wrapper_prefix
            if known_wrapper_prefix is not None
            else _archive_wrapper_prefix(ref)
        )
        if wrapper_prefix_sink is not None:
            wrapper_prefix_sink.append(wrap)
        if not wrap:
            if chain_status_sink is not None:
                chain_status_sink.append(JournalChainStatus(segments=()))
            return
        with codec.open_member(ref.path, f"{wrap}{HEAD_SEGMENT}") as raw:
            if raw is None:
                if chain_status_sink is not None:
                    chain_status_sink.append(JournalChainStatus(segments=()))
                return
            with io.TextIOWrapper(
                raw, encoding="utf-8", errors="replace", newline="\n"
            ) as text:
                head_iter = iter(text)
                first_prev, first_invalid, declared, _, pending = _read_prefix_status(head_iter)
                if not declared or first_prev is None:
                    status = JournalChainStatus(
                        segments=(HEAD_SEGMENT,),
                        invalid_predecessor=first_invalid,
                        declared_rotation=declared,
                    )
                    if chain_status_sink is not None:
                        chain_status_sink.append(status)
                    yield from pending
                    yield from head_iter
                    return
                rotated_prefix = wrap

    tmp_dir = Path(tempfile.mkdtemp(prefix=f"agentlog-rot-{ref.id}-"))
    try:
        seg_root = _stage_archive_journals(
            ref.path, tmp_dir, wrapper_prefix=rotated_prefix or ""
        )
        yield from iter_history_lines_with_status(live_segment_opener(seg_root), sink)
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
                ref.path, wrapper_prefix=resolved_wrap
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
        "missing_journal_predecessor": chain_status.missing_predecessor,
        "invalid_journal_predecessor": chain_status.invalid_predecessor,
        "journal_limit_exceeded": chain_status.limit_exceeded,
        "journal_chain_complete": chain_status.complete,
        "schema_era": _SCHEMA_ERA_BY_SOURCE.get(accounting_source, "unknown"),
    }
