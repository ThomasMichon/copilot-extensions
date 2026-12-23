"""Verify capture and replay of sequenced transcript observations."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from agent_logger.usage_capture import capture_usage
from agent_logger.usage_ledger import ARTIFACT


def _fixture(source: Path) -> Path:
    session = source / "session-state" / "example"
    session.mkdir(parents=True)
    with closing(sqlite3.connect(source / "session-store.db")) as db, db:
        db.execute(
            "CREATE TABLE assistant_usage_events "
            "(session_id TEXT, created_at TEXT, model TEXT)"
        )
    return session


def _event(sequence: int, duration: int) -> str:
    return json.dumps({
        "id": f"event-{sequence}",
        "type": "session.usage_record",
        "timestamp": f"2026-01-01T00:00:0{sequence}Z",
        "data": {"usage": {
            "model": "model-a", "inputTokens": 10, "duration": duration,
            "accounting": {
                "sourceSessionId": "example", "usageId": "usage-1", "sequence": sequence,
            },
        }},
    }) + "\n"


def test_capture_preserves_distinct_sequences_with_same_usage_id(tmp_path: Path) -> None:
    session = _fixture(tmp_path)
    transcript = session / "events.jsonl"
    transcript.write_text(_event(1, 100), encoding="utf-8")
    assert capture_usage(tmp_path, {"example"}).complete

    transcript.write_text(_event(1, 100) + _event(2, 200), encoding="utf-8")
    assert capture_usage(tmp_path, {"example"}).complete

    evidence = session / ARTIFACT
    before = evidence.read_bytes()
    rows = json.loads(before)["records"]
    assert sorted(row["values"]["sequence"] for row in rows) == [1, 2]
    assert all(row["multiplicity"] == 1 for row in rows)
    assert capture_usage(tmp_path, {"example"}).updated == 0
    assert evidence.read_bytes() == before


def test_capture_rejects_conflicting_values_for_same_sequence(tmp_path: Path) -> None:
    session = _fixture(tmp_path)
    transcript = session / "events.jsonl"
    transcript.write_text(_event(1, 100), encoding="utf-8")
    assert capture_usage(tmp_path, {"example"}).complete
    evidence = session / ARTIFACT
    before = evidence.read_bytes()

    transcript.write_text(_event(1, 200), encoding="utf-8")
    outcome = capture_usage(tmp_path, {"example"})

    assert not outcome.complete
    assert any("conflicting source-qualified accounting observation" in msg for msg in outcome.failures)
    assert evidence.read_bytes() == before
