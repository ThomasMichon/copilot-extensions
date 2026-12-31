"""Bounded transcript accounting reads without retaining conversation content."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, NoReturn

from agent_logger.journal_chain import PrefixFilter, history_start, predecessor_names
from agent_logger.sync.publication_directory import PublicationDirectory, publication_directory
from agent_logger.usage_ledger import MAX_RECORDS, UsageEvidenceError, validate_values

MAX_TRANSCRIPT_BYTES = 64 * 1024 * 1024
MAX_LINE_BYTES = 4 * 1024 * 1024
MAX_EVENTS = 200000
FIELDS = {
    "model": "model", "inputTokens": "input_tokens", "outputTokens": "output_tokens",
    "cacheReadTokens": "cache_read_tokens", "cacheWriteTokens": "cache_write_tokens",
    "reasoningTokens": "reasoning_tokens", "duration": "duration_ms",
    "cost": "request_multiplier",
    "apiCallId": "api_call_id", "parentToolCallId": "parent_tool_call_id",
    "agentId": "agent_id",
}


def _invalid_constant(value: str) -> NoReturn:
    raise ValueError("nonfinite JSON constant")


def project_usage_line(line: bytes, session_id: str) -> dict[str, Any] | None:
    if not line.endswith(b"\n"):
        raise UsageEvidenceError("transcript has an unstable partial tail")
    try:
        event = json.loads(line, parse_constant=_invalid_constant)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise UsageEvidenceError("transcript contains invalid JSON") from exc
    if not isinstance(event, dict):
        raise UsageEvidenceError("transcript event is not an object")
    if event.get("type") != "session.usage_record":
        return None
    data = event.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("usage"), dict):
        raise UsageEvidenceError("transcript usage record is malformed")
    usage = data["usage"]
    values = {target: usage[name] for name, target in FIELDS.items() if name in usage}
    values["created_at"] = event.get("timestamp")
    accounting = usage.get("accounting")
    if isinstance(accounting, dict):
        for original, target in (
            ("sourceSessionId", "source_session_id"), ("sequence", "sequence"),
            ("usageId", "usage_id"),
        ):
            if original in accounting:
                values[target] = accounting[original]
    meter = usage.get("copilotUsage")
    if isinstance(meter, dict) and "totalNanoAiu" in meter:
        values["total_nano_aiu"] = meter["totalNanoAiu"]
    if event.get("id") is not None:
        values["event_id"] = event["id"]
    return {
        "source": "transcript", "session_id": session_id,
        "values": validate_values(values),
    }


class UsageScan:
    """Project usage records across segments under one shared transcript bound."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.records: list[dict[str, Any]] = []
        self.count = self.consumed = 0

    def read(
        self, stream: BinaryIO, prefix: PrefixFilter | None = None,
        on_link: Callable[[str], None] | None = None,
    ) -> None:
        while True:
            line = stream.readline(MAX_LINE_BYTES + 1)
            if not line:
                return
            self.consumed += len(line)
            self.count += 1
            if (
                len(line) > MAX_LINE_BYTES or self.consumed > MAX_TRANSCRIPT_BYTES
                or self.count > MAX_EVENTS
            ):
                raise UsageEvidenceError("transcript read limit exceeded")
            if prefix is not None:
                history, previous = prefix.accept(line)
                if previous is not None and on_link is not None:
                    on_link(previous)
                if not history:
                    continue
            self.add(project_usage_line(line, self.session_id))

    def add(self, record: dict[str, Any] | None) -> None:
        if record is not None:
            if len(self.records) >= MAX_RECORDS:
                raise UsageEvidenceError("transcript accounting record limit exceeded")
            self.records.append(record)


@contextmanager
def _stable_segment(directory: PublicationDirectory, name: str) -> Iterator[BinaryIO | None]:
    try:
        stream = directory.open(name)
    except FileNotFoundError:
        yield None
        return
    with stream:
        before = os.fstat(stream.fileno())
        yield stream
        after = os.fstat(stream.fileno())
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise UsageEvidenceError("transcript changed during accounting capture")


def scan_predecessors(directory: PublicationDirectory, previous: str, scan: UsageScan) -> None:
    """Add the original history of a head's rotated predecessors, oldest first."""

    def read_previous(name: str) -> str | bool | None:
        with _stable_segment(directory, name) as older:
            if older is None:
                return False
            found, _ = history_start(older, MAX_LINE_BYTES)
            older.seek(0, os.SEEK_END)
            return found

    for name in predecessor_names(previous, read_previous):
        with _stable_segment(directory, name) as older:
            if older is None:
                raise UsageEvidenceError("rotated transcript segment changed during capture")
            scan.read(older, PrefixFilter())


def read_transcript_usage(session: Path, session_id: str) -> list[dict[str, Any]]:
    """Read modern per-call meters only; checkpoints/shutdown totals stay separate.

    A rotated journal contributes every ``events.<n>.jsonl`` predecessor's
    original history once, before the head, under one shared bound.
    """
    scan = UsageScan(session_id)
    with publication_directory(session, create=False) as directory:
        with directory.open("events.jsonl") as stream:
            before = os.fstat(stream.fileno())
            if before.st_size > MAX_TRANSCRIPT_BYTES:
                raise UsageEvidenceError("transcript byte limit exceeded")
            scan.read(
                stream, PrefixFilter(),
                lambda previous: scan_predecessors(directory, previous, scan),
            )
            after = os.fstat(stream.fileno())
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise UsageEvidenceError("transcript changed during accounting capture")
    return scan.records
