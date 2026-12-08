"""Usage readers count a rotated session journal's original history once."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_logger import usage_transcript
from agent_logger.sessions import SessionRef
from agent_logger.usage_progress import TranscriptProgress, read_transcript_progress
from agent_logger.usage_reader import read_session_events


def _usage(tokens: int) -> dict[str, Any]:
    return {
        "type": "session.usage_record", "timestamp": "2026-01-01T00:00:00Z",
        "id": f"event-{tokens}",
        "data": {"usage": {"model": "test-model", "inputTokens": tokens}},
    }


def _line(value: dict[str, Any]) -> bytes:
    return json.dumps(value).encode() + b"\n"


def _rotated(tmp_path: Path) -> Path:
    """events.1.jsonl holds usage 1,2; the head replays 2 as a checkpoint and adds 3."""
    session = tmp_path / "source" / "session-state" / "session"
    session.mkdir(parents=True)
    link = {
        "type": "session.journal_link",
        "data": {"version": 1, "previousFile": "events.1.jsonl", "sessionId": "s"},
    }
    replay = _usage(2)
    replay["checkpoint"] = True
    (session / "events.jsonl").write_bytes(_line(link) + _line(replay) + _line(_usage(3)))
    (session / "events.1.jsonl").write_bytes(_line(_usage(1)) + _line(_usage(2)))
    return session


def _finish(session: Path, cache: Path) -> TranscriptProgress:
    previous = -1
    for _ in range(100):
        result = read_transcript_progress(
            session, session.name, cache, byte_budget=512, event_budget=2,
        )
        assert result.offset > previous
        previous = result.offset
        if result.complete:
            return result
    pytest.fail("finite source did not converge within its measured budgets")


def test_rotated_journal_counts_original_history_once(tmp_path: Path) -> None:
    session = _rotated(tmp_path)

    full = usage_transcript.read_transcript_usage(session, session.name)
    progress = _finish(session, tmp_path / "cache")

    assert sorted(row["values"]["input_tokens"] for row in full) == [1, 2, 3]
    assert sorted(
        (row["values"]["input_tokens"], row.get("multiplicity", 1))
        for row in progress.records
    ) == [(1, 1), (2, 1), (3, 1)]


def test_rotated_journal_reads_session_events_across_segments(tmp_path: Path) -> None:
    session = _rotated(tmp_path)

    events = read_session_events(SessionRef(session.name, "live", session, session.parent))

    assert [event["data"]["usage"]["inputTokens"] for event in events] == [1, 2, 3]
