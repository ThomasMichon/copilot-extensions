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


def read_member_compat(ref: sessions.SessionRef, member: str) -> bytes | None:
    """Read *member* from *ref*, falling back to a validated ``<id>/`` wrapper."""
    raw = sessions.read_member(ref, member)
    if raw is not None or not ref.is_archive:
        return raw
    prefix = _archive_wrapper_prefix(ref)
    if not prefix:
        return None
    return sessions.codec_for_archive(ref.path).read_member(ref.path, f"{prefix}{member}")


def read_workspace_compat(ref: sessions.SessionRef) -> dict[str, str]:
    """Read ``workspace.yaml`` honoring sidecars and legacy wrapped archives."""
    raw = read_member_compat(ref, "workspace.yaml")
    if not raw:
        return {}
    return sessions.parse_workspace_text(raw.decode("utf-8", errors="replace"))


def read_origin_compat(ref: sessions.SessionRef) -> dict[str, Any]:
    """Read ``origin.json`` honoring sidecars and legacy wrapped archives."""
    raw = read_member_compat(ref, "origin.json")
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def read_usage_evidence_fallback(ref: sessions.SessionRef) -> list[dict[str, Any]]:
    raw = read_member_compat(ref, "usage-evidence.json")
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


def _peek_archive_head_link(
    archive: Path, head_member: str
) -> tuple[bool, str | None, str | None]:
    """Lazily read only the head's link prefix without buffering the full transcript."""
    codec = sessions.codec_for_archive(archive)
    with codec.open_member(archive, head_member) as raw:
        if raw is None:
            return False, None, None
        with io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="\n") as text:
            previous, invalid_prev, declared, _, _ = _read_prefix_status(iter(text))
            return True, previous if declared else None, invalid_prev


def inspect_archive_journal_chain_bounded(
    archive: Path,
    *,
    wrapper_prefix: str = "",
) -> JournalChainStatus:
    """Inspect an archive's journal chain with bounded memory (disk-backed on rotation)."""
    head_member = f"{wrapper_prefix}{HEAD_SEGMENT}"
    exists, first_prev, first_invalid = _peek_archive_head_link(archive, head_member)
    if not exists:
        return JournalChainStatus(segments=())
    if first_invalid is not None:
        return JournalChainStatus(
            segments=(HEAD_SEGMENT,),
            invalid_predecessor=first_invalid,
            declared_rotation=True,
        )
    if first_prev is None:
        return JournalChainStatus(segments=(HEAD_SEGMENT,), declared_rotation=False)

    # Only rotated archives extract rotated segment files to disk (one bounded pass).
    codec = sessions.codec_for_archive(archive)
    tmp_dir = Path(tempfile.mkdtemp(prefix="agentlog-jchain-"))
    try:
        def _wanted(name: str) -> bool:
            if wrapper_prefix:
                return name.startswith(wrapper_prefix) and _is_journal_segment_name(
                    name[len(wrapper_prefix) :]
                )
            return _is_journal_segment_name(name)

        codec.extract_members(archive, tmp_dir, _wanted)
        seg_root = (
            tmp_dir / Path(*wrapper_prefix.rstrip("/").split("/"))
            if wrapper_prefix
            else tmp_dir
        )
        return inspect_journal_chain(live_segment_opener(seg_root))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def iter_events_lines(
    ref: sessions.SessionRef,
    *,
    since_cutoff_epoch: float | None = None,
    chain_status_sink: list[Any] | None = None,
) -> Iterator[str]:
    """Stream original history lines for live or archived (canonical/wrapped) sessions."""
    sink: list[JournalChainStatus] = []

    if ref.kind == "live":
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
    wrap_prefix = _archive_wrapper_prefix(ref)
    head_member = f"{wrap_prefix}{HEAD_SEGMENT}"

    # Fast, bounded-memory path for non-rotated archives: stream head directly!
    exists, first_prev, first_invalid = _peek_archive_head_link(ref.path, head_member)
    if not exists:
        if chain_status_sink is not None:
            chain_status_sink.append(JournalChainStatus(segments=()))
        return
    if first_prev is None:
        if chain_status_sink is not None:
            chain_status_sink.append(
                JournalChainStatus(
                    segments=(HEAD_SEGMENT,),
                    invalid_predecessor=first_invalid,
                    declared_rotation=first_invalid is not None,
                )
            )
        with codec.open_member(ref.path, head_member) as raw:
            if raw is None:
                return
            with io.TextIOWrapper(
                raw, encoding="utf-8", errors="replace", newline="\n"
            ) as text:
                yield from text
        return

    # Rotated archive: stage journal segments on disk in one bounded pass and stream.
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"agentlog-rot-{ref.id}-"))
    try:
        def _wanted(name: str) -> bool:
            if wrap_prefix:
                return name.startswith(wrap_prefix) and _is_journal_segment_name(
                    name[len(wrap_prefix) :]
                )
            return _is_journal_segment_name(name)

        codec.extract_members(ref.path, tmp_dir, _wanted)
        seg_root = (
            tmp_dir / Path(*wrap_prefix.rstrip("/").split("/"))
            if wrap_prefix
            else tmp_dir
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
            chain_status = inspect_archive_journal_chain_bounded(
                ref.path, wrapper_prefix=_archive_wrapper_prefix(ref)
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
