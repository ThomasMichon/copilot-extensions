"""Tests for reading rotated session journals as their original history."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agent_logger.journal_chain import iter_session_history
from agent_logger.segmenter.turn_stream import TurnStream


def _line(event_type: str, data: dict[str, Any], **extra: Any) -> str:
    return json.dumps({"type": event_type, "data": data, "timestamp": "t", **extra}) + "\n"


def _link(previous: str) -> str:
    return _line("session.journal_link", {"version": 1, "previousFile": previous, "sessionId": "s"})


def _write(path: Path, *lines: str) -> None:
    path.write_text("".join(lines), encoding="utf-8")


def _rotated_session(root: Path) -> Path:
    d = root / "s"
    d.mkdir()
    _write(d / "events.1.jsonl", _line("user.message", {"content": "first"}))
    _write(
        d / "events.2.jsonl",
        _link("events.1.jsonl"),
        _line("user.message", {"content": "first"}, checkpoint=True),
        _line("user.message", {"content": "second"}),
    )
    _write(
        d / "events.jsonl",
        _link("events.2.jsonl"),
        _line("user.message", {"content": "second"}, checkpoint=True),
        _line("user.message", {"content": "third"}),
    )
    return d


def test_turn_stream_reads_history_across_rotated_segments(tmp_path: Path) -> None:
    d = _rotated_session(tmp_path)

    turns = list(TurnStream(d, cutoff=None, max_tool_output=100))

    assert [t["user_message"] for t in turns] == ["first", "second", "third"]


def test_missing_predecessor_starts_at_oldest_surviving_segment(tmp_path: Path) -> None:
    d = _rotated_session(tmp_path)
    (d / "events.1.jsonl").unlink()

    contents = [json.loads(line)["data"]["content"] for line in iter_session_history(d)]

    assert contents == ["second", "third"]


def test_unrotated_journal_is_read_whole(tmp_path: Path) -> None:
    _write(tmp_path / "events.jsonl", _line("user.message", {"content": "only"}))

    assert len(list(iter_session_history(tmp_path))) == 1
