"""Tests for reading rotated session journals as their original history."""

from __future__ import annotations

import json
import tarfile
import tempfile
from collections.abc import Iterable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

import pytest

from agent_logger.journal_chain import (
    iter_history_lines,
    iter_session_history,
    live_segment_opener,
)
from agent_logger.segmenter.turn_stream import TurnStream
from agent_logger.sessions import SessionRef, TarGzCodec, open_events_stream

_SESSION_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"


def _line(event_type: str, data: dict[str, Any], **extra: Any) -> str:
    return json.dumps({"type": event_type, "data": data, "timestamp": "t", **extra}) + "\n"


def _link(previous: str) -> str:
    return _line(
        "session.journal_link", {"version": 1, "previousFile": previous, "sessionId": "s"},
    )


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


def _contents(lines: Iterable[str]) -> list[str]:
    return [json.loads(line)["data"]["content"] for line in lines]


def test_linked_predecessor_segment_reads_as_absent(tmp_path: Path) -> None:
    d = _rotated_session(tmp_path)
    outside = tmp_path / "outside.jsonl"
    _write(outside, _line("user.message", {"content": "secret"}))
    (d / "events.1.jsonl").unlink()
    try:
        (d / "events.1.jsonl").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")

    assert _contents(iter_session_history(d)) == ["second", "third"]
    ref = SessionRef(_SESSION_ID, "live", d)
    with open_events_stream(ref) as lines:
        assert lines is not None
        assert _contents(lines) == ["second", "third"]


def test_head_is_opened_once_from_discovery_through_replay(tmp_path: Path) -> None:
    d = _rotated_session(tmp_path)
    live = live_segment_opener(d)
    opened: list[str] = []

    def opener(name: str) -> AbstractContextManager[Iterable[str] | None]:
        opened.append(name)
        return live(name)

    assert _contents(iter_history_lines(opener)) == ["first", "second", "third"]
    # Reopening the head for replay could pair the chain with a rotated head.
    assert opened.count("events.jsonl") == 1


def test_archive_segments_are_read_in_one_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = _rotated_session(tmp_path)
    for n in range(3, 6):
        (d / f"events.{n}.jsonl").write_text("", encoding="utf-8")
    store = tmp_path / "store"
    store.mkdir()
    archive = store / f"{_SESSION_ID}.tar.gz"
    TarGzCodec().archive_dir(d, archive)
    opens = 0
    real_open = tarfile.open

    def counting_open(*args: Any, **kwargs: Any) -> Any:
        nonlocal opens
        opens += 1
        return real_open(*args, **kwargs)

    monkeypatch.setattr(tarfile, "open", counting_open)
    ref = SessionRef(_SESSION_ID, "archive", archive, store)
    with open_events_stream(ref) as lines:
        assert lines is not None
        assert _contents(lines) == ["first", "second", "third"]

    assert opens <= 2


def test_zip_history_reads_once_and_cleans_up_after_early_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_logger import session_codecs

    d = _rotated_session(tmp_path)
    for n in range(3, 6):
        (d / f"events.{n}.jsonl").write_text("", encoding="utf-8")
    store = tmp_path / "store"
    store.mkdir()
    archive = store / f"{_SESSION_ID}.zip"
    session_codecs.ZipCodec().archive_dir(d, archive)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    opens = 0
    real_open_zip = session_codecs._open_zip

    def counting_open_zip(path: Path) -> Any:
        nonlocal opens
        opens += 1
        return real_open_zip(path)

    monkeypatch.setattr(session_codecs, "_open_zip", counting_open_zip)
    ref = SessionRef(_SESSION_ID, "archive", archive, store)
    with open_events_stream(ref) as lines:
        assert lines is not None
        # Leave while an extracted predecessor segment is still open.
        assert json.loads(next(lines))["data"]["content"] == "first"

    assert opens <= 2
    assert list(scratch.iterdir()) == []
