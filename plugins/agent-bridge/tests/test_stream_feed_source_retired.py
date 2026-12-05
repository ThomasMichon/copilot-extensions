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


class _HandoffClient(_Client):
    """``s1`` retires its source; ``s2`` is the live successor and completes a turn."""

    def __init__(self, *, handoff: bool) -> None:
        super().__init__()
        self.handoff = handoff
        self.streamed: list[str] = []
        self.successor_settled = False

    def stream_events(
        self, sid: str, *, after: int = 0, caller_id: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        self.streamed.append(sid)
        if sid == "s1":
            events = [{"id": "1", "event": "session_handoff", "data": {"rolled_to": "s2"}}] if self.handoff else []
            events.append({"id": "", "event": "bridge_control",
                           "data": {"code": "source_unavailable", "message": "retired"}})
            return iter(events)
        return self._successor_turn()

    def _successor_turn(self) -> Iterator[dict[str, Any]]:
        yield {"id": "1", "event": "agent_message", "data": {"text": "done"}}
        self.successor_settled = True
        yield {"id": "2", "event": "turn_complete", "data": {}}

    def get_session(self, sid: str) -> dict[str, str]:
        return {"status": "idle" if sid == "s2" and self.successor_settled else "running"}


def _successor_lookup(
    client: Any, target: str, *, prior_session_id: str | None = None,
    require_successor: bool = False, grace_s: float | None = None,
) -> str | None:
    # Inventory still projects the retired predecessor until a successor is required.
    if not require_successor:
        return "s1"
    return None if prior_session_id == "s2" else "s2"


@pytest.mark.parametrize("handoff", [False, True])
def test_followed_reader_switches_to_the_successor_when_the_source_retires(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], handoff: bool,
) -> None:
    monkeypatch.setattr(m, "_RECONNECT_BACKOFF", 0)
    monkeypatch.setattr(m, "_STREAM_404_GRACE_S", 0.0)
    monkeypatch.setattr(m, "_wait_for_worktree_read_target", _successor_lookup)
    client = _HandoffClient(handoff=handoff)
    result = _stream_feed(client, "s1", caller_id=None, renderer=_Renderer(), command_timeout=0,
                          follow_handle="tree")
    assert result == "complete"
    assert client.streamed == ["s1", "s2"]
    assert "continuing to follow" in capsys.readouterr().err


class _StatusNoticeClient(_Client):
    """A plain stream carrying the id-less ``session_status`` notice before the turn ends."""

    def __init__(self) -> None:
        super().__init__()
        self.acks: list[int] = []
        self.settled = False

    def stream_events(
        self, sid: str, *, after: int = 0, caller_id: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        yield {"id": "1", "event": "agent_message", "data": {"text": "done"}}
        yield {"id": "", "event": "session_status", "data": {"status": "stopped"}}
        self.settled = True
        yield {"id": "2", "event": "turn_complete", "data": {}}

    def ack_cursor(self, sid: str, up_to: int, *, caller_id: str | None = None) -> int:
        self.acks.append(up_to)
        return up_to

    def get_session(self, sid: str) -> dict[str, str]:
        return {"status": "stopped" if self.settled else "running"}


def test_reader_ignores_the_cursor_neutral_status_notice() -> None:
    """The generic frame path (unchanged from earlier readers) neither acks nor stops on the notice."""
    client = _StatusNoticeClient()
    result = _stream_feed(client, "s1", caller_id=None, renderer=_Renderer(), command_timeout=0)
    assert result == "complete"
    assert client.acks == [1, 2]


class _RefreshingClient(_Client):
    """The first stream reports a replaced history; the reconnect replays it from the start."""

    def __init__(self) -> None:
        super().__init__()
        self.afters: list[int] = []
        self.settled = False

    def get_cursor(self, sid: str, *, caller_id: str | None = None) -> int:
        return 3

    def stream_events(
        self, sid: str, *, after: int = 0, caller_id: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        self.afters.append(after)
        if len(self.afters) == 1:
            yield {"id": "", "event": "bridge_control",
                   "data": {"code": "history_refreshing", "message": "replaced", "action": "reconnect", "after": 0}}
            return
        yield {"id": "1", "event": "agent_message", "data": {"text": "replayed"}}
        self.settled = True
        yield {"id": "2", "event": "turn_complete", "data": {}}

    def get_session(self, sid: str) -> dict[str, str]:
        return {"status": "idle" if self.settled else "running"}


def test_stream_feed_replays_a_replaced_history_instead_of_reporting_unavailable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(m, "_RECONNECT_BACKOFF", 0)
    client = _RefreshingClient()
    result = _stream_feed(client, "s1", caller_id=None, renderer=_Renderer(), command_timeout=0)
    assert result == "complete"
    assert client.afters == [3, 0]
    assert "unavailable" not in capsys.readouterr().err


def test_only_replaying_event_readers_declare_refresh_awareness(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undeclared readers get the terminal outcome instead of a replay hint they would ignore."""
    from agent_bridge.client import BridgeClient

    seen: list[dict[str, str] | None] = []

    def capture(self: BridgeClient, path: str, *, params: dict[str, str] | None = None,
                **_: Any) -> Iterator[dict[str, Any]]:
        seen.append(params)
        return iter(())

    monkeypatch.setattr(BridgeClient, "_stream_sse", capture)
    client = BridgeClient("http://127.0.0.1:0", "tok")
    client.stream_events("s", after=3)  # the CLI feed, which replays from 0
    client.stream_events("s", after=3, controlled=True, caller_id="c")  # e.g. startup observation
    client.stream_events("s", after=3, refresh_aware=False)
    assert [(p or {}).get("refresh_aware") for p in seen] == ["true", None, None]
