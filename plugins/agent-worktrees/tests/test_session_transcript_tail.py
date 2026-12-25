"""Tests for bounded --tail transcript reads in agent-worktrees."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_worktrees import session_tail, session_tracking_cli, sessions


def _write_events(session_dir: Path, session_id: str, records: list[str]) -> Path:
    path = session_dir / session_id / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(records) + "\n", encoding="utf-8")
    return path


def test_read_renderable_transcript_tail_matches_full_slice_across_chunks(
    tmp_path: Path,
) -> None:
    session_id = "11111111-2222-3333-4444-555555555555"
    records: list[str] = []
    for i in range(40):
        records.append(
            json.dumps(
                {
                    "type": "user.message" if i % 2 == 0 else "assistant.message",
                    "data": {"content": f"msg-{i}-" + ("x" * 180)},
                }
            )
        )
        # Non-renderable noise and a malformed line interspersed.
        records.append(json.dumps({"type": "debug.noop", "seq": i}))
        if i == 35:
            records.append("{not-valid-json")

    events_file = _write_events(tmp_path, session_id, records)
    tail = session_tail.read_renderable_transcript_tail(
        events_file,
        sessions._RENDERABLE_EVENT_TYPES,
        tail=5,
        chunk_size=1024,
    )
    assert len(tail) == 5
    assert [ev["data"]["content"].split("-")[1] for ev in tail] == [
        "35",
        "36",
        "37",
        "38",
        "39",
    ]


def test_read_session_transcript_tail_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    session_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path)
    records = [
        json.dumps({"type": "user.message", "data": {"content": f"turn-{i}"}})
        for i in range(10)
    ]
    _write_events(tmp_path, session_id, records)

    full = sessions.read_session_transcript(session_id)
    tailed = sessions.read_session_transcript(session_id, tail=3)
    assert tailed == full[-3:]

    import argparse

    rc = session_tracking_cli.cmd_session_transcript(
        argparse.Namespace(session_id=session_id, tail=2, json=True)
    )
    assert rc == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["session_id"] == session_id
    assert [ev["data"]["content"] for ev in payload["events"]] == [
        "turn-8",
        "turn-9",
    ]

    rc_bad = session_tracking_cli.cmd_session_transcript(
        argparse.Namespace(session_id=session_id, tail=0, json=True)
    )
    assert rc_bad != 0


def test_read_renderable_transcript_tail_handles_multi_chunk_single_record(
    tmp_path: Path,
) -> None:
    session_id = "22222222-3333-4444-5555-666666666666"
    huge_payload = "A" * 25_000
    records = [
        json.dumps({"type": "user.message", "data": {"content": "first"}}),
        json.dumps({"type": "assistant.message", "data": {"content": huge_payload}}),
    ]
    events_file = _write_events(tmp_path, session_id, records)
    tail = session_tail.read_renderable_transcript_tail(
        events_file,
        sessions._RENDERABLE_EVENT_TYPES,
        tail=1,
        chunk_size=1024,
    )
    assert len(tail) == 1
    assert tail[0]["data"]["content"] == huge_payload

