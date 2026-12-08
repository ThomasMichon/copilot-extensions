"""Usage readers count a rotated session journal's original history once."""

from __future__ import annotations

import io
import json
import tarfile
import zipfile
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, BinaryIO

import pytest

from agent_logger import session_codecs, usage_transcript
from agent_logger.sessions import SessionRef
from agent_logger.sync.publication_directory import PublicationDirectory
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
    for _ in range(100):
        result = read_transcript_progress(
            session, session.name, cache, byte_budget=512, event_budget=2,
        )
        # Each pass reads predecessor or head bytes until complete.
        assert result.consumed > 0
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


@pytest.mark.parametrize("kind", ["tar", "zip"])
def test_rotated_archive_reads_chain_in_one_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    session = _rotated(tmp_path)
    names = ("events.jsonl", "events.1.jsonl")
    members = [(name, (session / name).read_bytes()) for name in names]
    archive = tmp_path / ("s.tar.gz" if kind == "tar" else "s.zip")
    if kind == "tar":
        with tarfile.open(archive, "w:gz") as tar:
            for name, data in members:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    else:
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as out:
            for name, data in members:
                out.writestr(name, data)
    opened: list[Path] = []
    original = session_codecs._open_stable_archive

    def counting(path: Path) -> AbstractContextManager[BinaryIO]:
        opened.append(path)
        return original(path)

    monkeypatch.setattr(session_codecs, "_open_stable_archive", counting)

    events = read_session_events(SessionRef("s", "archive", archive, tmp_path))

    assert [event["data"]["usage"]["inputTokens"] for event in events] == [1, 2, 3]
    # One archive traversal serves the head and every predecessor segment.
    assert opened == [archive]


def test_rotated_progress_budgets_predecessors_beyond_one_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _rotated(tmp_path)
    filler = {"type": "user.message", "data": {"content": "x" * 200}}
    older = session / "events.1.jsonl"
    older.write_bytes(_line(_usage(1)) + _line(filler) * 20 + _line(_usage(2)))
    # The whole-file scan cap must not govern bounded progress passes.
    monkeypatch.setattr(usage_transcript, "MAX_TRANSCRIPT_BYTES", 1024)
    cache = tmp_path / "cache"
    passes = 0
    while True:
        passes += 1
        assert passes < 200, "predecessor progress did not converge"
        result = read_transcript_progress(
            session, session.name, cache, byte_budget=512, event_budget=3,
        )
        assert result.consumed <= 512
        if result.complete:
            break

    assert passes > 2
    assert sorted(
        (row["values"]["input_tokens"], row.get("multiplicity", 1))
        for row in result.records
    ) == [(1, 1), (2, 1), (3, 1)]


def test_rotated_progress_discovers_predecessors_within_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Link discovery is charged: no pass reads more segment bytes than its budget."""
    session = _rotated(tmp_path)
    replay = _usage(1)
    replay["checkpoint"] = True
    replay["data"]["pad"] = "x" * 150
    link = {
        "type": "session.journal_link",
        "data": {"version": 1, "previousFile": "events.1.jsonl", "sessionId": "s"},
    }
    # events.2 has a large checkpoint prefix; the head now links to it.
    (session / "events.2.jsonl").write_bytes(
        _line(link) + _line(replay) * 6 + _line(_usage(2))
    )
    (session / "events.1.jsonl").write_bytes(_line(_usage(1)))
    head_link = {
        "type": "session.journal_link",
        "data": {"version": 1, "previousFile": "events.2.jsonl", "sessionId": "s"},
    }
    (session / "events.jsonl").write_bytes(_line(head_link) + _line(_usage(3)))

    read: dict[str, int] = {}
    original = PublicationDirectory.open

    class Counting:
        def __init__(self, stream: BinaryIO, name: str) -> None:
            self._stream, self._name = stream, name

        def readline(self, size: int = -1) -> bytes:
            line = self._stream.readline(size)
            read[self._name] = read.get(self._name, 0) + len(line)
            return line

        def read(self, size: int = -1) -> bytes:
            data = self._stream.read(size)
            read[self._name] = read.get(self._name, 0) + len(data)
            return data

        def __getattr__(self, attr: str) -> Any:
            return getattr(self._stream, attr)

        def __enter__(self) -> Counting:
            return self

        def __exit__(self, *exc: object) -> None:
            self._stream.close()

    def counting_open(self: Any, name: str, *, protected: bool = False) -> Any:
        stream = original(self, name, protected=protected)
        return Counting(stream, name) if name.startswith("events") else stream

    monkeypatch.setattr(PublicationDirectory, "open", counting_open)
    cache = tmp_path / "cache"
    for _ in range(100):
        read.clear()
        result = read_transcript_progress(
            session, session.name, cache, byte_budget=400, event_budget=50,
        )
        assert sum(read.values()) <= 400
        if result.complete:
            break
    else:
        pytest.fail("predecessor discovery did not converge")

    assert set(read) <= {"events.jsonl", "events.1.jsonl", "events.2.jsonl"}
    assert sorted(
        (row["values"]["input_tokens"], row.get("multiplicity", 1))
        for row in result.records
    ) == [(1, 1), (2, 1), (3, 1)]
