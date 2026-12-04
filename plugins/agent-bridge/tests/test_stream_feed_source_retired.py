"""The built-in CLI reader treats a retired event source as terminal."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from agent_bridge import __main__ as m
from agent_bridge.client import BridgeClientError
from agent_bridge.session_streaming_cli import _stream_feed


class _Renderer:
    def heartbeat_line(self, elapsed: float) -> str:
        return ""

    def tool_progress_line(self, data: dict[str, Any]) -> str:
        return ""

    def render_event(self, etype: str, data: dict[str, Any]) -> str:
        return ""


class _Client:
    def __init__(self) -> None:
        self.streams = 0

    def get_cursor(self, sid: str, *, caller_id: str | None = None) -> int:
        return 0

    def stream_events(
        self, sid: str, *, after: int = 0, caller_id: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        self.streams += 1
        if self.streams > 1:
            raise BridgeClientError(404, "session not found")
        return iter([{
            "id": "",
            "event": "bridge_control",
            "data": {"code": "source_unavailable", "message": "the session's event source is unavailable",
                     "action": "full_reconcile"},
        }])

    def refresh_endpoint(self) -> bool:
        return False

    def ack_cursor(self, sid: str, up_to: int, *, caller_id: str | None = None) -> int:
        return up_to

    def read_range(self, sid: str, *, start: int = 0, end: int | None = None) -> list[dict[str, Any]]:
        return []

    def get_session(self, sid: str) -> dict[str, str]:
        return {"status": "running"}


def test_stream_feed_ends_when_the_event_source_is_retired(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """A retired event source is terminal: no 404 retry loop, no restart framing."""
    monkeypatch.setattr(m, "_RECONNECT_BACKOFF", 0)
    monkeypatch.setattr(m, "_STREAM_404_GRACE_S", 0.0)
    client = _Client()
    result = _stream_feed(client, "s1", caller_id=None, renderer=_Renderer(), command_timeout=0)
    assert result == "unavailable"
    assert client.streams == 1
    err = capsys.readouterr().err
    assert "Session s1 is unavailable" in err
    assert "[RETRY]" not in err


class _RewindClient(_Client):
    def __init__(self) -> None:
        super().__init__()
        self.acks: list[int] = []

    def get_cursor(self, sid: str, *, caller_id: str | None = None) -> int:
        return 3

    def stream_events(
        self, sid: str, *, after: int = 0, caller_id: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        self.streams += 1
        assert after == 3
        return iter([
            {"id": "", "event": "bridge_control",
             "data": {"code": "cursor_invalidated", "action": "rewind", "after": 0, "prior_cursor": 3}},
            {"id": "1", "event": "agent_message", "data": {"text": "new-one"}},
            {"id": "2", "event": "agent_message", "data": {"text": "new-two"}},
            {"id": "3", "event": "agent_message", "data": {"text": "next"}},
            {"id": "4", "event": "turn_complete", "data": {}},
        ])

    def ack_cursor(self, sid: str, up_to: int, *, caller_id: str | None = None) -> int:
        self.acks.append(up_to)
        return up_to

    def get_session(self, sid: str) -> dict[str, str]:
        return {"status": "idle"}


class _RecordingRenderer(_Renderer):
    def __init__(self) -> None:
        self.rendered: list[str] = []

    def render_event(self, etype: str, data: dict[str, Any]) -> str:
        self.rendered.append(str(data.get("text", etype)))
        return ""


def test_stream_feed_rewinds_onto_a_replaced_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rewind control resets the reader's cursor so replacement records are not skipped."""
    monkeypatch.setattr(m, "_RECONNECT_BACKOFF", 0)
    client = _RewindClient()
    renderer = _RecordingRenderer()
    result = _stream_feed(client, "s1", caller_id="c", renderer=renderer, command_timeout=0)
    assert result == "complete"
    assert client.streams == 1
    assert renderer.rendered == ["new-one", "new-two", "next", "turn_complete"]
    assert client.acks == [1, 2, 3, 4]
