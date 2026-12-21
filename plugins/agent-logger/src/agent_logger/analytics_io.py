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
from typing import Any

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


def read_archive_metadata_if_missing(
    ref: sessions.SessionRef,
    workspace: dict[str, str],
    origin: dict[str, Any],
    *,
    wrapper_prefix: str,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Fill missing ``workspace`` / ``origin`` from an archive using one layout decision."""
    if not ref.is_archive:
        return workspace, origin
    ws = workspace or read_workspace_compat(ref, wrapper_prefix=wrapper_prefix)
    org = origin or read_origin_compat(ref, wrapper_prefix=wrapper_prefix)
    return ws, org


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
    """Selectively stage ONLY journal files from a canonical or wrapped archive on disk.

    Never extracts non-journal attachments; enforces member-count and total
    byte budgets (``MAX_ARCHIVE_MEMBERS``, ``MAX_ARCHIVE_MEMBER_BYTES``,
    ``MAX_ARCHIVE_BYTES``) for wrapped archives just as canonical extraction does.
    """
    codec = sessions.codec_for_archive(archive)
    if not wrapper_prefix:
        codec.extract_members(archive, dest_dir, _is_journal_segment_name)
        return dest_dir

    # Wrapped archive: selectively stream ONLY <wrapper_prefix>events[.n].jsonl
    # into dest_dir (stripped to root-relative filenames) under strict byte caps.
    members = [
        m
        for m in codec.list_members(archive)
        if m.startswith(wrapper_prefix) and _is_journal_segment_name(m[len(wrapper_prefix) :])
    ]
    if len(members) > MAX_ARCHIVE_MEMBERS:
        raise ValueError("wrapped session archive exceeds journal member budget")
    total_bytes = 0
    for member in members:
        stripped = member[len(wrapper_prefix) :]
        out_path = dest_dir / stripped
        member_bytes = 0
        with codec.open_member(archive, member) as src:
            if src is None:
                continue
            with out_path.open("wb") as dst:
                while chunk := src.read(1024 * 1024):
                    member_bytes += len(chunk)
                    total_bytes += len(chunk)
                    if member_bytes > MAX_ARCHIVE_MEMBER_BYTES or total_bytes > MAX_ARCHIVE_BYTES:
                        raise ValueError("wrapped session journal exceeds extraction byte budget")
                    dst.write(chunk)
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
    with codec.open_member(ref.path, HEAD_SEGMENT) as raw:
        if raw is not None:
            found_canonical = True
            if wrapper_prefix_sink is not None:
                wrapper_prefix_sink.append("")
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
                rotated_prefix = ""

    if not found_canonical:
        wrap = _archive_wrapper_prefix(ref)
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
