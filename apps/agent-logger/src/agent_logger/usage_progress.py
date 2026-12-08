"""Rebuildable, content-free transcript progress for bounded scheduled passes."""

from __future__ import annotations

import hashlib
import json
import os
from bisect import bisect_right
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_logger import usage_transcript
from agent_logger.journal_chain import PrefixFilter, segment_number
from agent_logger.session_codecs import _file_identity, _file_revision
from agent_logger.sync.lock import sync_lock
from agent_logger.sync.publication_directory import PublicationDirectory, publication_directory
from agent_logger.usage_ledger import MAX_BYTES, MAX_RECORDS, UsageEvidenceError, UsageObservations

SCHEMA = "agent-logger.transcript-progress"


@dataclass
class TranscriptBudget:
    remaining: int
    last_session: str | None = None


@dataclass(frozen=True)
class TranscriptProgress:
    records: list[dict[str, Any]]
    complete: bool
    consumed: int
    offset: int
    size: int
    rebuilt: bool = False
    reason: str = "work budget"


def _encode(value: dict[str, Any]) -> bytes:
    output = bytearray()
    encoder = json.JSONEncoder(
        sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":")
    )
    for part in encoder.iterencode(value):
        output.extend(part.encode("utf-8"))
        if len(output) > MAX_BYTES:
            raise UsageEvidenceError("transcript progress byte limit exceeded")
    return bytes(output)


def _read_state(
    directory: PublicationDirectory, name: str, limit: int,
) -> tuple[dict[str, Any] | None, bool]:
    try:
        with directory.open(name, protected=True) as stream:
            if os.fstat(stream.fileno()).st_size > limit:
                return None, True
            raw = stream.read(limit + 1)
    except FileNotFoundError:
        return None, False
    try:
        state = json.loads(raw)
        digest = state.pop("digest")
        if len(raw) > limit or digest != hashlib.sha256(_encode(state)).hexdigest():
            return None, True
        return state, False
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None, True


def _load(
    directory: PublicationDirectory, name: str, source: str, session_id: str,
) -> tuple[dict[str, Any] | None, bool]:
    state, rebuilt = _read_state(directory, name, MAX_BYTES)
    if state is None:
        return None, rebuilt
    try:
        if (
            set(state) != {
                "schema", "version", "source", "session_id", "revision", "offset", "events",
                "prefix", "prior_events", "records", "segments", "segment_offset",
                "segment_prefix",
            }
            or state["schema"] != SCHEMA
            or type(state["version"]) is not int or state["version"] != 3
            or not _valid_segments(state["segments"])
            or type(state["segment_offset"]) is not int or state["segment_offset"] < 0
            or (not state["segments"] and state["segment_offset"] != 0)
            or (
                state["segments"] and not state["segments"][0]["revision"]
                and (state["segment_offset"] or state["segment_prefix"] != "start")
            )
            or (
                state["segments"] and state["segments"][0]["revision"]
                and state["segment_offset"] > state["segments"][0]["revision"][2]
            )
            or state["segment_prefix"] not in ("start", "skip", "done")
            or state["source"] != source or state["session_id"] != session_id
            or not isinstance(state["revision"], list) or len(state["revision"]) != 5
            or any(type(value) is not int or value < 0 for value in state["revision"])
            or type(state["offset"]) is not int
            or not 0 <= state["offset"] <= state["revision"][2]
            or type(state["events"]) is not int or not 0 <= state["events"] <= state["offset"]
            or type(state["prior_events"]) is not int or state["prior_events"] < 0
            or state["prefix"] not in ("start", "skip", "done")
            or not isinstance(state["records"], list) or len(state["records"]) > MAX_RECORDS
            or any(
                not isinstance(row, dict) or row.get("source") != "transcript"
                for row in state["records"]
            )
        ):
            return None, True
        records = UsageObservations(session_id)
        for row in state["records"]:
            records.add(dict(row, session_id=session_id))
        normalized = records.records()
        if normalized != state["records"] or sum(row["multiplicity"] for row in normalized) > (
            state["events"] + state["prior_events"]
        ):
            return None, True
        return state, False
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None, True


def _valid_segments(value: object) -> bool:
    """At most the segment being read plus its discovered, unopened predecessor."""
    if not isinstance(value, list) or len(value) > 2 or not all(
        isinstance(item, dict) and set(item) == {"name", "revision"}
        and isinstance(item["name"], str) and segment_number(item["name"]) is not None
        and isinstance(item["revision"], list) and len(item["revision"]) in (0, 5)
        and all(type(part) is int and part >= 0 for part in item["revision"])
        for item in value
    ):
        return False
    if len(value) == 2 and (value[1]["revision"] or _number(value[1]) >= _number(value[0])):
        return False
    return True


def _segment_revision(stream: Any) -> list[int]:
    return list(_file_revision(os.fstat(stream.fileno())))


def _number(segment: dict[str, Any]) -> int:
    # Validated canonical names always carry a positive number.
    return segment_number(segment["name"]) or 0


@contextmanager
def capture_order(
    cache_root: Path | None, source: Path, sessions: list[str], budget: TranscriptBudget,
) -> Iterator[tuple[list[str], bool]]:
    if cache_root is None or not sessions:
        yield sessions, False
        return
    identity = os.path.normcase(str(source.absolute()))
    name = "capture-" + hashlib.sha256(identity.encode("utf-8")).hexdigest() + ".json"
    with publication_directory(cache_root, create=not cache_root.exists()) as directory:
        with sync_lock(directory.path / f".{name}.lock", timeout=0, wait=False) as acquired:
            if not acquired:
                raise UsageEvidenceError("accounting collection order writer is busy")
            directory.unlink(f"{name}.tmp")
            saved, rebuilt = _read_state(directory, name, 4096)
            if saved is not None and (
                set(saved) != {"schema", "source", "last_session"}
                or saved.get("schema") != "agent-logger.capture-order"
                or saved.get("source") != identity
                or not isinstance(saved.get("last_session"), str)
                or not 1 <= len(saved["last_session"]) <= 128
            ):
                saved, rebuilt = None, True
            index = bisect_right(sessions, saved["last_session"]) if saved else 0
            ordered = sessions[index:] + sessions[:index]
            state = {
                "schema": "agent-logger.capture-order", "source": identity,
                "last_session": ordered[0],
            }
            # Reserve progress before work so even a killed first reader rotates.
            _save(directory, name, state)
            try:
                yield ordered, rebuilt
            finally:
                if budget.last_session is not None and budget.last_session != ordered[0]:
                    _save(directory, name, dict(state, last_session=budget.last_session))


def _save(directory: PublicationDirectory, name: str, state: dict[str, Any]) -> None:
    output = _encode(dict(state, digest=hashlib.sha256(_encode(state)).hexdigest()))
    temporary = f"{name}.tmp"
    try:
        with directory.create(temporary) as stream:
            stream.write(output)
            stream.flush()
            os.fsync(stream.fileno())
        directory.replace(temporary, name)
    finally:
        directory.unlink(temporary)


def read_transcript_progress(
    session: Path, session_id: str, cache_root: Path, *,
    byte_budget: int | None = None, event_budget: int | None = None,
    total_budget: TranscriptBudget | None = None,
) -> TranscriptProgress:
    """Resume only an unchanged source revision; revalidate changed generations.

    Appends, rewrites and replacements start at byte zero, rather than trusting
    a sampled boundary as proof that an old prefix is unchanged. Stable finite
    histories converge over bounded passes; unchanged completed sources need
    no transcript reads. The cache is disposable and never authorizes compaction.
    """
    byte_budget = usage_transcript.MAX_TRANSCRIPT_BYTES if byte_budget is None else byte_budget
    event_budget = usage_transcript.MAX_EVENTS if event_budget is None else event_budget
    if (
        type(byte_budget) is not int
        or byte_budget < 0
        or type(event_budget) is not int
        or event_budget < 1
    ):
        raise ValueError("invalid transcript work budget")
    if session.name != session_id:
        raise UsageEvidenceError("transcript session identity mismatch")
    if total_budget is not None:
        if type(total_budget.remaining) is not int or total_budget.remaining < 0:
            raise ValueError("invalid aggregate transcript work budget")
        byte_budget = min(byte_budget, total_budget.remaining)
    source = os.path.normcase(str(session.absolute()))
    name = hashlib.sha256(source.encode("utf-8")).hexdigest() + ".json"
    with publication_directory(cache_root, create=not cache_root.exists()) as cache:
        with sync_lock(cache.path / f".{name}.lock", timeout=0, wait=False) as acquired:
            if not acquired:
                raise UsageEvidenceError("transcript progress writer is busy")
            cache.unlink(f"{name}.tmp")
            saved, rebuilt = _load(cache, name, source, session_id)
            with publication_directory(session, create=False) as directory:
                with directory.open("events.jsonl") as stream:
                    before = os.fstat(stream.fileno())
                    named = directory.stat("events.jsonl")
                    if _file_identity(before) != _file_identity(named):
                        raise UsageEvidenceError("transcript changed while opening")
                    revision = list(_file_revision(before))
                    state = saved if saved and saved["revision"] == revision else {
                        "schema": SCHEMA, "version": 3, "source": source, "session_id": session_id,
                        "revision": revision, "offset": 0, "events": 0, "prefix": "start",
                        "prior_events": 0, "records": [], "segments": [],
                        "segment_offset": 0, "segment_prefix": "start",
                    }
                    offset = state["offset"]
                    prior_events = state["prior_events"]
                    prefix = PrefixFilter(state["prefix"])
                    segments: list[dict[str, Any]] = [dict(item) for item in state["segments"]]
                    segment_offset = state["segment_offset"]
                    segment_prefix = state["segment_prefix"]
                    stream.seek(offset)
                    records = UsageObservations(session_id)
                    for row in state["records"]:
                        records.add(dict(row, session_id=session_id))
                    consumed = events = segment_events = 0
                    reason = "work budget"

                    def charge(line: bytes) -> None:
                        nonlocal consumed
                        consumed += len(line)
                        if total_budget is not None:
                            total_budget.remaining -= len(line)
                            if line:
                                total_budget.last_session = session_id

                    def budget_left() -> bool:
                        return consumed < byte_budget and events + segment_events < event_budget

                    while budget_left():
                        if not segments:
                            if offset >= before.st_size:
                                break
                            remaining = byte_budget - consumed
                            line = stream.readline(
                                min(usage_transcript.MAX_LINE_BYTES + 1, remaining)
                            )
                            charge(line)
                            if not line:
                                raise UsageEvidenceError(
                                    "transcript ended before its snapshot size"
                                )
                            if len(line) > usage_transcript.MAX_LINE_BYTES:
                                raise UsageEvidenceError("transcript read limit exceeded")
                            if not line.endswith(b"\n"):
                                if stream.tell() == before.st_size:
                                    reason = "partial tail"
                                break
                            history, previous = prefix.accept(line)
                            if previous is not None:
                                # Predecessors are immutable; discover and read them
                                # lazily, newest first, under this pass's budgets.
                                segments = [{"name": previous, "revision": []}]
                                segment_offset, segment_prefix = 0, "start"
                            record = (
                                usage_transcript.project_usage_line(line, session_id)
                                if history else None
                            )
                            if record is not None:
                                records.add(record)
                            offset = stream.tell()
                            events += 1
                            continue
                        segment = segments[0]
                        try:
                            older = directory.open(segment["name"])
                        except FileNotFoundError:
                            # A missing predecessor ends the surviving history.
                            segments.pop(0)
                            segment_offset, segment_prefix = 0, "start"
                            continue
                        with older:
                            if not segment["revision"]:
                                segment["revision"] = _segment_revision(older)
                            elif _segment_revision(older) != segment["revision"]:
                                raise UsageEvidenceError(
                                    "rotated transcript segment changed during capture"
                                )
                            older.seek(segment_offset)
                            older_prefix = PrefixFilter(segment_prefix)
                            while budget_left():
                                line = older.readline(
                                    min(
                                        usage_transcript.MAX_LINE_BYTES + 1,
                                        byte_budget - consumed,
                                    )
                                )
                                if not line:
                                    break
                                charge(line)
                                if len(line) > usage_transcript.MAX_LINE_BYTES:
                                    raise UsageEvidenceError("transcript read limit exceeded")
                                if not line.endswith(b"\n"):
                                    if older.tell() < segment["revision"][2]:
                                        # Budget split the line; reread it next pass.
                                        break
                                    raise UsageEvidenceError(
                                        "rotated transcript segment has a partial tail"
                                    )
                                history, found = older_prefix.accept(line)
                                if found is not None and len(segments) == 1:
                                    number = segment_number(found)
                                    if number is not None and number < _number(segment):
                                        # The segment's own link names the next one;
                                        # no separate prefix probe is needed.
                                        segments.append({"name": found, "revision": []})
                                record = (
                                    usage_transcript.project_usage_line(line, session_id)
                                    if history else None
                                )
                                if record is not None:
                                    records.add(record)
                                segment_offset = older.tell()
                                segment_events += 1
                                prior_events += 1
                            segment_prefix = older_prefix.state
                            if _segment_revision(older) != segment["revision"]:
                                raise UsageEvidenceError(
                                    "rotated transcript segment changed during capture"
                                )
                            if segment_offset < segment["revision"][2]:
                                break
                        segments.pop(0)
                        segment_offset, segment_prefix = 0, "start"
                    if (
                        _file_revision(before) != _file_revision(os.fstat(stream.fileno()))
                        or _file_revision(named) != _file_revision(directory.stat("events.jsonl"))
                    ):
                        raise UsageEvidenceError("transcript changed during accounting capture")
                    state = dict(
                        state, offset=offset, events=state["events"] + events,
                        prefix=prefix.state, prior_events=prior_events, records=records.records(),
                        segments=segments, segment_offset=segment_offset,
                        segment_prefix=segment_prefix,
                    )
            if state != saved:
                _save(cache, name, state)
            return TranscriptProgress(
                [dict(row, session_id=session_id) for row in state["records"]],
                offset == before.st_size and not state["segments"], consumed, offset,
                before.st_size, rebuilt, reason,
            )
