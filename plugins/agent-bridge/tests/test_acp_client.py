"""Tests for AcpClient session-update -> event emission fidelity."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypeVar, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_remote_driver.session_preferences import PreferenceApplicationError
from acp.client.connection import ClientSideConnection
from acp.schema import (
    AgentMessageChunk,
    ContentToolCallContent,
    ElicitationFormSessionMode,
    SetSessionConfigOptionResponse,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
)
from packaging.version import Version
from pydantic import ValidationError

from agent_bridge.acp_client import AcpClient, resolve_acp_model_config
from agent_bridge.native_turn_transport import NativeTurnAttempt, NativeTurnTransport


def _client_with_recorder() -> tuple[AcpClient, list[tuple[str, dict[str, Any]]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    client = AcpClient(on_event=lambda t, d: events.append((t, d)))
    return client, events


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("lost", [False, True])
async def test_sdk_compatibility_prompt_wire_and_outcome(native: bool, lost: bool) -> None:
    client, _ = _client_with_recorder()
    text = "Original prompt \u03bb\nsecond line"
    result = SimpleNamespace(stop_reason="end_turn")
    prompt = AsyncMock(return_value=result)
    if lost:
        prompt.side_effect = ConnectionResetError("synthetic transport loss")
    client._connection = cast(ClientSideConnection, SimpleNamespace(prompt=prompt))
    client._acp_session_id = "sdk-compat"
    attempt = None
    owner = SimpleNamespace(
        client=client, connection=client._connection, require_current=MagicMock(),
        consumer=SimpleNamespace(native_session_id="sdk-compat"),
        installation=object(), admission=object(),
        db=SimpleNamespace(
            prepare_native_turn_handoff=MagicMock(return_value={"id": "handoff"}),
            begin_native_turn_handoff=MagicMock(return_value=True),
            record_native_turn_handoff=MagicMock(),
        ),
    )
    if native:
        attempt = NativeTurnAttempt(cast(NativeTurnTransport, owner), 0, text)
    if lost:
        with pytest.raises(ConnectionResetError, match="synthetic transport loss"):
            await client._prompt_or_transport_lost(text, native_attempt=attempt)
    else:
        assert await client._prompt_or_transport_lost(text, native_attempt=attempt) is result
    prompt.assert_awaited_once()
    assert prompt.await_args is not None
    assert prompt.await_args.kwargs["session_id"] == "sdk-compat"
    blocks = prompt.await_args.kwargs["prompt"]
    assert len(blocks) == 1 and isinstance(blocks[0], TextContentBlock)
    assert blocks[0].model_dump(mode="json", by_alias=True, exclude_none=True) == {
        "type": "text", "text": text,
    }
    if native:
        owner.db.begin_native_turn_handoff.assert_called_once()
        owner.db.record_native_turn_handoff.assert_called_once()
        assert owner.db.record_native_turn_handoff.call_args.kwargs["outcome"] == (
            "unknown" if lost else "native_accepted"
        )
    else:
        owner.db.prepare_native_turn_handoff.assert_not_called()


def test_tool_call_start_emits_raw_input() -> None:
    client, events = _client_with_recorder()
    client._handle_session_update(
        ToolCallStart(
            session_update="tool_call",
            tool_call_id="tc1",
            title="Read file",
            kind="read",
            raw_input={"path": "/etc/hosts"},
        )
    )
    assert events == [
        (
            "tool_call_start",
            {
                "tool_call_id": "tc1",
                "title": "Read file",
                "kind": "read",
                "raw_input": {"path": "/etc/hosts"},
            },
        )
    ]


def test_tool_call_update_emits_results() -> None:
    client, events = _client_with_recorder()
    client._handle_session_update(
        ToolCallStart(
            session_update="tool_call",
            tool_call_id="tc2",
            title="Run",
            kind="execute",
        )
    )
    client._handle_session_update(
        ToolCallProgress(
            session_update="tool_call_update",
            tool_call_id="tc2",
            status="completed",
            raw_output={"exit_code": 0, "stdout": "hello"},
        )
    )

    update = next(d for t, d in events if t == "tool_call_update")
    assert update["status"] == "completed"
    assert update["raw_output"] == {"exit_code": 0, "stdout": "hello"}
    # content list is always present (accumulated tool-result text)
    assert update["content"] == []


def _content_block(text: str) -> ContentToolCallContent:
    return ContentToolCallContent(
        type="content", content=TextContentBlock(type="text", text=text)
    )


def test_tool_call_update_content_only_on_terminal() -> None:
    """In-progress updates must NOT carry the accumulated content/raw_output.

    Emitting the growing accumulation on every progress chunk is O(n^2) in
    storage/CPU/SSE and backpressures the ingestion loop (dotfiles #99). Only the
    terminal update carries the full accumulated result -- the only point any
    consumer reads it (render._render_tool_update).
    """
    client, events = _client_with_recorder()
    client._handle_session_update(
        ToolCallStart(
            session_update="tool_call", tool_call_id="tc3", title="Run", kind="execute"
        )
    )
    # Two in-progress chunks accumulate internally but must emit empty content.
    for chunk in ("line1\n", "line2\n"):
        client._handle_session_update(
            ToolCallProgress(
                session_update="tool_call_update",
                tool_call_id="tc3",
                status="in_progress",
                content=[_content_block(chunk)],
                raw_output={"partial": True},
            )
        )
    in_progress = [d for t, d in events if t == "tool_call_update"]
    assert in_progress, "expected in-progress updates"
    assert all(d["content"] == [] for d in in_progress)
    assert all(d["raw_output"] is None for d in in_progress)

    # The terminal update carries the full accumulation.
    client._handle_session_update(
        ToolCallProgress(
            session_update="tool_call_update",
            tool_call_id="tc3",
            status="completed",
            raw_output={"exit_code": 0},
        )
    )
    final = [d for t, d in events if t == "tool_call_update"][-1]
    assert final["status"] == "completed"
    assert final["content"] == ["line1\n", "line2\n"]
    assert final["raw_output"] == {"exit_code": 0}


def test_load_session_replay_is_suppressed() -> None:
    """Replayed history during load_session must not be re-emitted (#706)."""
    from acp.schema import AgentMessageChunk, TextContentBlock

    client, events = _client_with_recorder()
    client._loading_session = True
    client._handle_session_update(
        AgentMessageChunk(
            session_update="agent_message_chunk",
            content=TextContentBlock(type="text", text="DONE"),
        )
    )
    assert events == []  # suppressed while loading

    client._loading_session = False
    client._handle_session_update(
        AgentMessageChunk(
            session_update="agent_message_chunk",
            content=TextContentBlock(type="text", text="DONE"),
        )
    )
    assert events == [("agent_message", {"text": "DONE"})]


def test_user_message_emitted_only_during_replay() -> None:
    """User prompts are captured on resync replay, not during a live turn.

    During a live turn the client already records the user message, so the
    agent's echo must not be re-emitted (it would duplicate). During a load
    replay (resync) the agent is the only source of the user's turns, so
    capture them to preserve user messages in the rebuilt log.
    """
    from acp.schema import TextContentBlock, UserMessageChunk

    client, events = _client_with_recorder()

    # Live turn: not loading -> user message chunk is NOT emitted.
    client._handle_session_update(
        UserMessageChunk(
            session_update="user_message_chunk",
            content=TextContentBlock(type="text", text="hello"),
        )
    )
    assert events == []

    # Resync replay: loading with suppression cleared -> emitted as user_message.
    client._loading_session = True
    client._suppress_replay = False
    client._handle_session_update(
        UserMessageChunk(
            session_update="user_message_chunk",
            content=TextContentBlock(type="text", text="add a pride theme"),
        )
    )
    assert events == [("user_message", {"content": "add a pride theme"})]


def test_child_exit_without_prompt_is_not_an_error() -> None:
    """An idle/just-resumed child exiting must not emit an error (#706)."""
    client, events = _client_with_recorder()
    client._prompt_in_flight = False
    client._handle_child_exit()
    assert events == []
    assert client._prompt_error is None


def test_child_exit_during_prompt_emits_error() -> None:
    """A child dying mid-turn is still surfaced as an error."""
    client, events = _client_with_recorder()
    client._prompt_in_flight = True
    client._handle_child_exit()
    assert any(t == "error" for t, _ in events)
    assert client._prompt_error is not None


class _FakeStderrStream:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)

    async def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""  # b"" = EOF


class _FakeProcWithStderr:
    def __init__(self, stderr: _FakeStderrStream) -> None:
        self.stderr = stderr
        self.stdin = object()
        self.stdout = object()
        self.returncode = 0


def test_read_stderr_always_captures_and_persists_child_log() -> None:
    """Child stderr is captured unconditionally (no AGENT_BRIDGE_DEBUG gate) and a
    bounded prefix is persisted as acp_child_log events, so an ACP launch/resume
    hang leaves a queryable trace (#1468)."""
    client, events = _client_with_recorder()
    client._prompt_in_flight = False  # idle resume -> _handle_child_exit no-ops
    client._process = cast(
        asyncio.subprocess.Process,
        _FakeProcWithStderr(
            _FakeStderrStream([b"Resuming...\n", b"loading extension foo\n"])
        ),
    )
    asyncio.run(client._read_stderr())

    child_logs = [d["text"] for t, d in events if t == "acp_child_log"]
    assert child_logs == ["Resuming...", "loading extension foo"]
    assert "loading extension foo" in client.stderr_tail()
    assert client._prompt_error is None  # idle exit is not an error


def test_read_stderr_caps_persisted_child_log_events() -> None:
    """acp_child_log persistence is capped to the startup window so a chatty child
    cannot grow the event log unbounded (#1468)."""
    client, events = _client_with_recorder()
    client._prompt_in_flight = False
    n = AcpClient.MAX_CHILD_LOG_EVENTS + 25
    client._process = cast(
        asyncio.subprocess.Process, _FakeProcWithStderr(_FakeStderrStream([b"line\n"] * n))
    )
    asyncio.run(client._read_stderr())

    child_logs = [1 for t, _ in events if t == "acp_child_log"]
    assert len(child_logs) == AcpClient.MAX_CHILD_LOG_EVENTS


def test_transport_lost_wakes_in_flight_prompt() -> None:
    """A host-mode transport drop mid-turn must fail the in-flight prompt
    instead of hanging forever on a reply that will never arrive (issue #22).

    Without the wake, ``send_prompt`` awaits ``connection.prompt()`` on a dead
    reader indefinitely and the session wedges in 'running' with no terminal
    event."""
    import asyncio
    from unittest.mock import MagicMock

    async def scenario() -> None:
        client, events = _client_with_recorder()
        client._host_mode = True
        client._acp_session_id = "acp-1"

        conn = MagicMock()

        async def _hang(*_args: object, **_kwargs: object) -> None:
            await asyncio.Event().wait()  # never resolves

        conn.prompt = _hang
        client._connection = conn

        task = asyncio.ensure_future(client.send_prompt("hi"))
        await asyncio.sleep(0.05)  # let the prompt start awaiting
        client.mark_transport_lost()

        with pytest.raises(ConnectionResetError):
            await asyncio.wait_for(task, timeout=1.0)

        assert any(t == "error" for t, _ in events)
        assert client._prompt_error is not None

    asyncio.run(scenario())


def test_host_child_exit_wakes_prompt_with_specific_error() -> None:
    """A dead Session Host child is not reported as a live transport."""
    import asyncio
    from unittest.mock import MagicMock

    async def scenario() -> None:
        client, events = _client_with_recorder()
        client._host_mode = True
        client._host_transport_alive = True
        client._acp_session_id = "acp-1"

        conn = MagicMock()

        async def _hang(*_args: object, **_kwargs: object) -> None:
            await asyncio.Event().wait()

        conn.prompt = _hang
        client._connection = conn

        task = asyncio.ensure_future(client.send_prompt("hi"))
        await asyncio.sleep(0.05)
        client.mark_host_child_exited(17)

        with pytest.raises(
            ConnectionResetError, match=r"Session Host child exited \(code=17\)"
        ):
            await asyncio.wait_for(task, timeout=1.0)

        assert client.is_running is False
        assert any(t == "host_child_exit" for t, _ in events)
        assert any(t == "error" for t, _ in events)

    asyncio.run(scenario())


def test_host_child_exit_latches_before_host_mode_initializes() -> None:
    """A fast child exit cannot be erased by start_streams initialization."""
    client, events = _client_with_recorder()

    client.mark_host_child_exited(9)
    client._host_mode = True

    assert client.is_running is False
    assert client.host_child_exit_code == 9
    assert client._host_child_exit_code == 9
    assert client._transport_lost_event.is_set()
    assert ("host_child_exit", {"exit_code": 9}) in events


@pytest.mark.asyncio
async def test_start_streams_preserves_latched_child_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host-mode initialization cannot resurrect a child already reported dead."""
    client, _events = _client_with_recorder()
    client.mark_host_child_exited(9)
    monkeypatch.setattr(client, "_init_connection", AsyncMock())

    async def _close() -> None:
        return None

    reader = asyncio.StreamReader()
    writer = MagicMock(spec=asyncio.StreamWriter)
    await client.start_streams(reader, writer, child_pid=123, closer=_close)

    assert client.is_running is False
    assert client.host_child_exit_code == 9
    assert client._transport_lost_event.is_set()


def test_transport_lost_does_not_disturb_a_completing_prompt() -> None:
    """When the prompt completes normally, the transport-lost race must not
    interfere -- a clean turn still emits turn_complete (issue #22)."""
    import asyncio
    from unittest.mock import MagicMock

    async def scenario() -> None:
        client, events = _client_with_recorder()
        client._host_mode = True
        client._acp_session_id = "acp-1"

        conn = MagicMock()

        async def _ok(*_args: object, **_kwargs: object) -> MagicMock:
            result = MagicMock()
            result.stop_reason = "end_turn"
            return result

        conn.prompt = _ok
        client._connection = conn

        await client.send_prompt("hi")
        assert any(t == "turn_complete" for t, _ in events)
        assert not any(t == "error" for t, _ in events)

    asyncio.run(scenario())


def _tool_call(client: AcpClient, tool_call_id: str, title: str = "Run task") -> None:
    client._handle_session_update(
        ToolCallStart(
            session_update="tool_call",
            tool_call_id=tool_call_id,
            title=title,
            kind="execute",
        )
    )


def _terminal(client: AcpClient, tool_call_id: str, text: str) -> None:
    """Drive a tool call to a completed terminal update carrying ``text``."""
    client._handle_session_update(
        ToolCallProgress(
            session_update="tool_call_update",
            tool_call_id=tool_call_id,
            status="completed",
            content=[_content_block(text)],
        )
    )


def test_background_task_launch_tracked() -> None:
    client, events = _client_with_recorder()
    assert client.has_active_background_tasks is False

    _tool_call(client, "tc-launch")
    _terminal(
        client,
        "tc-launch",
        "Agent started in background with agent_id: pr-daemon. "
        "You'll be notified when it finishes.",
    )

    assert client.has_active_background_tasks is True
    assert client.active_background_tasks == ["pr-daemon"]
    started = [d for t, d in events if t == "background_task_started"]
    assert started and started[-1]["agent_id"] == "pr-daemon"


def test_background_task_completion_clears() -> None:
    client, events = _client_with_recorder()
    _tool_call(client, "tc-launch")
    _terminal(
        client,
        "tc-launch",
        "Agent started in background with agent_id: pr-daemon.",
    )
    assert client.has_active_background_tasks is True

    _tool_call(client, "tc-read")
    _terminal(
        client,
        "tc-read",
        "Agent completed. agent_id: pr-daemon, name: pr-daemon, "
        "status: completed, duration: 10s",
    )

    assert client.has_active_background_tasks is False
    assert client.active_background_tasks == []
    finished = [d for t, d in events if t == "background_task_finished"]
    assert finished and finished[-1]["agent_id"] == "pr-daemon"
    assert finished[-1]["status"] == "completed"


def test_background_task_idle_clears() -> None:
    """An idle sub-agent is parked, not actively working -- it clears."""
    client, _ = _client_with_recorder()
    _tool_call(client, "tc1")
    _terminal(client, "tc1", "Agent started in background with agent_id: chatty.")
    assert client.has_active_background_tasks is True

    _tool_call(client, "tc2")
    _terminal(
        client,
        "tc2",
        "Agent is idle (waiting for messages). agent_id: chatty, status: idle",
    )
    assert client.has_active_background_tasks is False


def test_background_task_running_status_does_not_clear() -> None:
    """A non-terminal status sighting must NOT clear an active task."""
    client, _ = _client_with_recorder()
    _tool_call(client, "tc1")
    _terminal(client, "tc1", "Agent started in background with agent_id: worker.")

    _tool_call(client, "tc2")
    _terminal(
        client,
        "tc2",
        "Agent is still running. agent_id: worker, status: running",
    )
    assert client.has_active_background_tasks is True
    assert client.active_background_tasks == ["worker"]


def test_background_tasks_multiple_independent() -> None:
    client, _ = _client_with_recorder()
    _tool_call(client, "a")
    _terminal(client, "a", "Agent started in background with agent_id: one.")
    _tool_call(client, "b")
    _terminal(client, "b", "Agent started in background with agent_id: two.")
    assert client.active_background_tasks == ["one", "two"]

    _tool_call(client, "c")
    _terminal(client, "c", "Agent failed. agent_id: one, status: failed")
    assert client.active_background_tasks == ["two"]
    assert client.has_active_background_tasks is True


# --- per-session MCP injection (build_mcp_servers) ---------------------------

from acp.schema import (  # noqa: E402
    HttpMcpServer,
    McpServerStdio,
    SseMcpServer,
)

from agent_bridge.acp_client import build_mcp_servers  # noqa: E402


def test_build_mcp_servers_none_and_empty_yield_empty() -> None:
    assert build_mcp_servers(None) == []
    assert build_mcp_servers([]) == []


def test_build_mcp_servers_stdio_default_type() -> None:
    servers = build_mcp_servers(
        [
            {
                "name": "review-broker",
                "command": "/opt/id/.venv/bin/python",
                "args": ["-m", "broker.server"],
                "env": {"TOKEN": "abc", "PR": "42"},
            }
        ]
    )
    assert len(servers) == 1
    s = servers[0]
    assert isinstance(s, McpServerStdio)
    assert s.name == "review-broker"
    assert s.command == "/opt/id/.venv/bin/python"
    assert s.args == ["-m", "broker.server"]
    assert {e.name: e.value for e in s.env} == {"TOKEN": "abc", "PR": "42"}


def test_build_mcp_servers_http_and_sse() -> None:
    servers = build_mcp_servers(
        [
            {"type": "http", "name": "h", "url": "https://x/mcp",
             "headers": {"Authorization": "Bearer t"}},
            {"type": "sse", "name": "s", "url": "https://y/sse"},
        ]
    )
    assert isinstance(servers[0], HttpMcpServer)
    assert servers[0].url == "https://x/mcp"
    assert {h.name: h.value for h in servers[0].headers} == {"Authorization": "Bearer t"}
    assert isinstance(servers[1], SseMcpServer)
    assert servers[1].url == "https://y/sse"
    assert servers[1].headers == []


def test_build_mcp_servers_stdio_minimal_defaults() -> None:
    servers = build_mcp_servers([{"name": "m", "command": "/bin/echo"}])
    assert isinstance(servers[0], McpServerStdio)
    assert servers[0].args == []
    assert servers[0].env == []


def test_build_mcp_servers_rejects_bad_specs() -> None:
    with pytest.raises(ValueError):
        build_mcp_servers([{"command": "/bin/echo"}])  # missing name
    with pytest.raises(ValueError):
        build_mcp_servers([{"name": "m"}])  # stdio missing command
    with pytest.raises(ValueError):
        build_mcp_servers([{"type": "http", "name": "m"}])  # http missing url
    with pytest.raises(ValueError):
        build_mcp_servers([{"type": "bogus", "name": "m"}])  # unknown type


# -- ask_user elicitation ---------------------------------------------------


def _form_session_mode(
    tool_call_id: str, schema: dict[str, Any],
) -> ElicitationFormSessionMode:
    from acp.schema import ElicitationFormSessionMode, ElicitationSchema

    return ElicitationFormSessionMode(
        session_id="acp-1",
        tool_call_id=tool_call_id,
        requested_schema=ElicitationSchema.model_validate(schema),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("content", "invalid"), [
    ({"text": "1", "integer": 1, "number": 1.5, "boolean": False, "choices": ["1", "two"]}, False),
    ({"answer": {"nested": "value"}}, True),
    ({"answer": None}, True),
    ({"answer": [1, 2]}, True),
])
async def test_sdk_compatibility_elicitation_value_boundary(
    content: dict[str, Any], invalid: bool,
) -> None:
    client, _ = _client_with_recorder()
    client._acp_session_id = "acp-1"
    mode = _form_session_mode("tc-compat", {"type": "object", "properties": {}})
    task = asyncio.create_task(client._handle_elicitation("Synthetic question", mode))
    try:
        await asyncio.sleep(0)
        assert not task.done() and client.has_pending_elicitation("tc-compat")
        restricted = Version(version("agent-client-protocol")) >= Version("1")
        if restricted and invalid:
            with pytest.raises(ValidationError):
                client.resolve_elicitation("tc-compat", content)
            assert not task.done() and client.has_pending_elicitation("tc-compat")
            content = {"answer": "explicit replacement"}
        assert client.resolve_elicitation("tc-compat", content)
        result = await asyncio.wait_for(task, 1)
        assert result.content == content
        assert all(type(result.content[key]) is type(value) for key, value in content.items())
        assert not client.has_pending_elicitation("tc-compat")
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def test_ask_user_elicitation_emits_request_and_parks() -> None:
    """create_elicitation surfaces an ask_user_request event and blocks until
    a human answers -- it must never auto-answer."""
    import asyncio

    from acp.schema import AcceptElicitationResponse

    async def scenario() -> None:
        client, events = _client_with_recorder()
        client._acp_session_id = "acp-1"
        mode = _form_session_mode(
            "tc-ask",
            {"type": "object", "properties": {"choice": {"type": "string"}}},
        )

        task = asyncio.ensure_future(
            client._handle_elicitation("Pick one", mode)
        )
        await asyncio.sleep(0.05)  # let it emit + park

        # The question is surfaced, and nothing is resolved yet.
        assert ("ask_user_request", {
            "tool_call_id": "tc-ask",
            "message": "Pick one",
            "requested_schema": {
                "type": "object",
                "properties": {"choice": {"type": "string"}},
            },
        }) in events
        assert not task.done()
        assert client.has_pending_elicitation("tc-ask")

        # A human answers -> the parked future resolves with the content.
        assert client.resolve_elicitation("tc-ask", {"choice": "a"}) is True
        result = await asyncio.wait_for(task, timeout=1.0)
        assert isinstance(result, AcceptElicitationResponse)
        assert result.content == {"choice": "a"}
        assert not client.has_pending_elicitation("tc-ask")

    asyncio.run(scenario())


def test_resolve_elicitation_unknown_returns_false() -> None:
    client, _ = _client_with_recorder()
    assert client.resolve_elicitation("nope", {"x": 1}) is False


def test_pending_ask_user_surfaces_and_clears() -> None:
    """`pending_ask_user()` exposes parked questions (message + schema) for the
    host to answer, and empties once resolved -- the elicitation backstop
    (dotfiles#1275)."""
    import asyncio

    async def scenario() -> None:
        client, _ = _client_with_recorder()
        client._acp_session_id = "acp-1"
        schema = {"type": "object", "properties": {"choice": {"type": "string"}}}
        mode = _form_session_mode("tc-ask", schema)
        task = asyncio.ensure_future(client._handle_elicitation("Pick one", mode))
        await asyncio.sleep(0.05)

        pending = client.pending_ask_user()
        assert pending == [{
            "tool_call_id": "tc-ask",
            "message": "Pick one",
            "requested_schema": schema,
        }]

        assert client.resolve_elicitation("tc-ask", {"choice": "a"}) is True
        await asyncio.wait_for(task, timeout=1.0)
        assert client.pending_ask_user() == []

    asyncio.run(scenario())


def test_pending_ask_user_clears_on_withdraw() -> None:
    import asyncio

    async def scenario() -> None:
        client, _ = _client_with_recorder()
        client._acp_session_id = "acp-1"
        mode = _form_session_mode("tc-w", {"type": "object", "properties": {}})
        task = asyncio.ensure_future(client._handle_elicitation("m", mode))
        await asyncio.sleep(0.05)
        assert len(client.pending_ask_user()) == 1
        client._withdraw_elicitation("tc-w")
        await asyncio.wait_for(task, timeout=1.0)
        assert client.pending_ask_user() == []

    asyncio.run(scenario())


def test_ask_user_elicitation_decline_and_cancel() -> None:
    import asyncio

    from acp.schema import CancelElicitationResponse, DeclineElicitationResponse

    async def scenario() -> None:
        client, _ = _client_with_recorder()
        client._acp_session_id = "acp-1"
        mode = _form_session_mode(
            "tc-d", {"type": "object", "properties": {}}
        )
        task = asyncio.ensure_future(client._handle_elicitation("m", mode))
        await asyncio.sleep(0.05)
        assert client.resolve_elicitation("tc-d", None, action="decline") is True
        assert isinstance(await asyncio.wait_for(task, 1.0), DeclineElicitationResponse)

        mode2 = _form_session_mode(
            "tc-c", {"type": "object", "properties": {}}
        )
        task2 = asyncio.ensure_future(client._handle_elicitation("m", mode2))
        await asyncio.sleep(0.05)
        assert client.resolve_elicitation("tc-c", None, action="cancel") is True
        assert isinstance(await asyncio.wait_for(task2, 1.0), CancelElicitationResponse)

    asyncio.run(scenario())


def test_withdraw_elicitation_cancels_sole_pending() -> None:
    """An elicitation/complete withdrawal (agent no longer needs the answer)
    unwinds the parked request as cancelled."""
    import asyncio

    from acp.schema import CancelElicitationResponse

    async def scenario() -> None:
        client, _ = _client_with_recorder()
        client._acp_session_id = "acp-1"
        mode = _form_session_mode(
            "tc-w", {"type": "object", "properties": {}}
        )
        task = asyncio.ensure_future(client._handle_elicitation("m", mode))
        await asyncio.sleep(0.05)
        # id doesn't match the tool_call_id, but it's the sole pending one.
        client._withdraw_elicitation("some-elicitation-id")
        assert isinstance(await asyncio.wait_for(task, 1.0), CancelElicitationResponse)

    asyncio.run(scenario())


def test_shutdown_cancels_pending_elicitations() -> None:
    import asyncio

    from acp.schema import CancelElicitationResponse

    async def scenario() -> None:
        client, _ = _client_with_recorder()
        client._acp_session_id = "acp-1"
        mode = _form_session_mode(
            "tc-s", {"type": "object", "properties": {}}
        )
        task = asyncio.ensure_future(client._handle_elicitation("m", mode))
        await asyncio.sleep(0.05)
        await client.shutdown()
        assert isinstance(await asyncio.wait_for(task, 1.0), CancelElicitationResponse)

    asyncio.run(scenario())


def _agent_message(text: str) -> AgentMessageChunk:
    from acp.schema import AgentMessageChunk

    return AgentMessageChunk(
        session_update="agent_message_chunk",
        content=TextContentBlock(type="text", text=text),
    )


def test_in_turn_content_is_not_bracketed() -> None:
    """Content during a live turn must NOT get a synthetic boundary."""
    client, events = _client_with_recorder()
    client._prompt_in_flight = True
    client._handle_session_update(_agent_message("hello"))
    assert events == [("agent_message", {"text": "hello"})]
    assert client._out_of_turn_open is False


def test_out_of_turn_content_is_bracketed() -> None:
    """A post-turn out-of-turn burst is wrapped running -> content -> idle so
    the durable log always reaches a terminal state (#2835)."""
    import asyncio

    async def scenario() -> None:
        client, events = _client_with_recorder()
        client._out_of_turn_settle_delay = 0.05
        # Not in a turn, not loading -> out-of-turn content.
        client._handle_session_update(_agent_message("orphan 1"))
        client._handle_session_update(_agent_message("orphan 2"))

        # A single opening `running` precedes the burst; no `idle` yet.
        assert ("session_state_changed", {"status": "running"}) in events
        assert events[-1] == ("agent_message", {"text": "orphan 2"})
        assert client._out_of_turn_open is True
        idle_before = [e for e in events
                       if e == ("session_state_changed", {"status": "idle"})]
        assert idle_before == []

        # After quiescence the closing terminal `idle` fires -> log settles.
        await asyncio.sleep(0.12)
        assert events[-1] == ("session_state_changed", {"status": "idle"})
        assert client._out_of_turn_open is False
        opens = [e for e in events
                 if e == ("session_state_changed", {"status": "running"})]
        closes = [e for e in events
                  if e == ("session_state_changed", {"status": "idle"})]
        assert len(opens) == 1 and len(closes) == 1  # burst coalesced

    asyncio.run(scenario())


def test_new_turn_cancels_pending_out_of_turn_bracket() -> None:
    """A real turn starting must drop a lingering out-of-turn bracket so its
    closing idle can't fire mid-turn."""
    import asyncio

    async def scenario() -> None:
        client, _ = _client_with_recorder()
        client._out_of_turn_settle_delay = 5.0
        client._handle_session_update(_agent_message("orphan"))
        assert client._out_of_turn_open is True
        assert client._out_of_turn_settle_handle is not None
        client._cancel_out_of_turn()  # invoked by send_prompt at turn start
        assert client._out_of_turn_open is False
        assert client._out_of_turn_settle_handle is None

    asyncio.run(scenario())


# --------------------------------------------------------------------------
# Model / effort propagation over ACP (dotfiles#790)
# --------------------------------------------------------------------------

_MODEL_ENV = (
    "AGENT_BRIDGE_ACP_MODEL", "AGENT_CODESPACES_ACP_MODEL",
    "AGENT_BRIDGE_ACP_EFFORT", "AGENT_CODESPACES_ACP_EFFORT",
    "AGENT_BRIDGE_MODEL_PROPAGATE", "AGENT_CODESPACES_MODEL_PROPAGATE",
)


def _clear_model_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _MODEL_ENV:
        monkeypatch.delenv(name, raising=False)


def _model_config_options() -> list[dict[str, Any]]:
    """A copilot-shaped session/new configOptions payload (dict form)."""
    return [
        {
            "id": "model",
            "type": "select",
            "currentValue": "gpt-5.6-sol",
            "options": [
                {"value": "gpt-5.6-sol"},
                {"value": "claude-opus-4.8"},
                {"value": "auto"},
            ],
        },
        {
            "id": "reasoning_effort",
            "type": "select",
            "currentValue": "high",
            "options": [{"value": "high"}, {"value": "max"}, {"value": "medium"}],
        },
    ]


def _apply_client() -> AcpClient:
    client = AcpClient()
    connection = MagicMock()
    connection.set_config_option = AsyncMock()
    client._connection = connection
    client._acp_session_id = "sess-1"
    return client


def _mock_connection(client: AcpClient) -> MagicMock:
    assert isinstance(client._connection, MagicMock)
    return client._connection


_T = TypeVar("_T")


def _run(awaitable: Awaitable[_T]) -> _T:
    async def scenario() -> _T:
        return await awaitable

    return asyncio.run(scenario())


def test_resolve_model_config_env_overrides_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_model_env(monkeypatch)
    monkeypatch.setattr(
        "agent_bridge.acp_client._host_copilot_model_settings",
        lambda: {"model": "gpt-5.4", "reasoning_effort": "low"},
    )
    monkeypatch.setenv("AGENT_BRIDGE_ACP_MODEL", "claude-opus-4.8")
    monkeypatch.setenv("AGENT_CODESPACES_ACP_EFFORT", "max")
    cfg = resolve_acp_model_config()
    assert cfg == {"model": "claude-opus-4.8", "reasoning_effort": "max"}


def test_resolve_model_config_falls_back_to_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_model_env(monkeypatch)
    monkeypatch.setattr(
        "agent_bridge.acp_client._host_copilot_model_settings",
        lambda: {"model": "claude-opus-4.8", "reasoning_effort": "high"},
    )
    assert resolve_acp_model_config() == {
        "model": "claude-opus-4.8", "reasoning_effort": "high",
    }


def test_resolve_model_config_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_model_env(monkeypatch)
    monkeypatch.setattr(
        "agent_bridge.acp_client._host_copilot_model_settings",
        lambda: {"model": "claude-opus-4.8"},
    )
    monkeypatch.setenv("AGENT_BRIDGE_MODEL_PROPAGATE", "0")
    assert resolve_acp_model_config() == {}


def test_resolve_model_config_reads_config_files_in_precedence_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _clear_model_env(monkeypatch)
    cfg_dir = tmp_path / "bridge-cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(
        "agent_bridge.acp_client._host_copilot_model_settings",
        lambda: {"model": "host-model", "reasoning_effort": "low"},
    )

    # 1. Machine-local acp-defaults.json overrides host ~/.copilot/settings.json.
    (cfg_dir / "acp-defaults.json").write_text(
        json.dumps({"model": "dropin-model", "reasoning_effort": "medium"}),
        encoding="utf-8",
    )
    assert resolve_acp_model_config() == {
        "model": "dropin-model", "reasoning_effort": "medium",
    }

    # 2. Machine-local config.yaml#acp_defaults overrides acp-defaults.json per field.
    (cfg_dir / "config.yaml").write_text(
        "acp_defaults:\n  model: service-model\n",
        encoding="utf-8",
    )
    assert resolve_acp_model_config() == {
        "model": "service-model", "reasoning_effort": "medium",
    }

    # 3. In-repo .copilot-extensions/agent-bridge/config.yaml#acp_defaults wins over machine-local.
    repo = tmp_path / "sample-repo"
    (repo / ".git").mkdir(parents=True)
    repo_cfg = repo / ".copilot-extensions" / "agent-bridge" / "config.yaml"
    repo_cfg.parent.mkdir(parents=True)
    repo_cfg.write_text(
        "acp_defaults:\n  reasoning_effort: high\n",
        encoding="utf-8",
    )
    assert resolve_acp_model_config(repo_root=repo) == {
        "model": "service-model", "reasoning_effort": "high",
    }

    # 4. Explicit env override still takes precedence when set.
    monkeypatch.setenv("AGENT_BRIDGE_ACP_MODEL", "env-model")
    assert resolve_acp_model_config(repo_root=repo) == {
        "model": "env-model", "reasoning_effort": "high",
    }


def test_resolve_model_config_elevated_inherits_primary_acp_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _clear_model_env(monkeypatch)
    primary = tmp_path / "bridge-primary"
    elevated = primary / "elevated"
    elevated.mkdir(parents=True)
    (primary / "acp-defaults.json").write_text(
        json.dumps({"model": "primary-model", "reasoning_effort": "high"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(elevated))
    monkeypatch.setattr(
        "agent_bridge.acp_client._host_copilot_model_settings",
        lambda: {"model": "host-model", "reasoning_effort": "low"},
    )
    assert resolve_acp_model_config() == {
        "model": "primary-model", "reasoning_effort": "high",
    }


def test_apply_model_config_uses_repo_root_acp_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _clear_model_env(monkeypatch)
    monkeypatch.setattr(
        "agent_bridge.acp_client._host_copilot_model_settings",
        lambda: {"model": "gpt-5.4", "reasoning_effort": "low"},
    )
    repo = tmp_path / "repo-with-defaults"
    (repo / ".git").mkdir(parents=True)
    repo_cfg = repo / ".copilot-extensions" / "agent-bridge" / "config.yaml"
    repo_cfg.parent.mkdir(parents=True)
    repo_cfg.write_text(
        "acp_defaults:\n  model: claude-opus-4.8\n  reasoning_effort: max\n",
        encoding="utf-8",
    )
    client = AcpClient(repo_root=repo)
    connection = MagicMock()
    connection.set_config_option = AsyncMock()
    client._connection = connection
    client._acp_session_id = "sess-1"
    _run(client._apply_model_config(_model_config_options()))
    calls = {
        c.kwargs["config_id"]: c.kwargs["value"]
        for c in _mock_connection(client).set_config_option.call_args_list
    }
    assert calls == {"model": "claude-opus-4.8", "reasoning_effort": "max"}


def test_apply_model_config_keeps_event_loop_responsive_during_slow_defaults_lookup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import threading

    _clear_model_env(monkeypatch)
    started = threading.Event()
    release = threading.Event()

    def slow_resolve(*, repo_root: Any = None) -> dict[str, str]:
        started.set()
        release.wait(timeout=5.0)
        return {"model": "claude-opus-4.8", "reasoning_effort": "max"}

    monkeypatch.setattr("agent_bridge.acp_client.resolve_acp_model_config", slow_resolve)
    repo = tmp_path / "slow-repo"
    (repo / ".git").mkdir(parents=True)

    async def scenario() -> dict[str, str]:
        from agent_bridge.acp_defaults import prepare_caller_acp_options

        ticks = 0

        async def ticker() -> None:
            nonlocal ticks
            while not started.is_set():
                await asyncio.sleep(0.01)
            for _ in range(3):
                ticks += 1
                await asyncio.sleep(0.01)
            release.set()

        ticker_task = asyncio.create_task(ticker())
        opts = await prepare_caller_acp_options({"preference_source": "caller-settings"}, repo)
        await ticker_task
        assert ticks == 3
        assert opts["repo_root"] == repo
        assert opts["caller_preferences"] == {
            "model": "claude-opus-4.8", "reasoning_effort": "max",
        }
        client = AcpClient(**opts)
        connection = MagicMock()
        connection.set_config_option = AsyncMock()
        client._connection = connection
        client._acp_session_id = "sess-1"
        monkeypatch.setattr(
            "agent_bridge.acp_client.resolve_acp_model_config",
            lambda **_kw: (_ for _ in ()).throw(AssertionError("should reuse pre-resolved defaults")),
        )
        await client._apply_model_config(_model_config_options())
        return {
            c.kwargs["config_id"]: c.kwargs["value"]
            for c in connection.set_config_option.call_args_list
        }

    assert _run(scenario()) == {"model": "claude-opus-4.8", "reasoning_effort": "max"}


def test_remote_repo_hint_uses_controller_checkout_not_remote_cwd_or_affinity_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_bridge.acp_defaults import prepare_caller_acp_options, resolve_local_repo_hint
    from agent_bridge.transport import SpawnTarget

    _clear_model_env(monkeypatch)
    monkeypatch.setattr(
        "agent_bridge.acp_client._host_copilot_model_settings",
        lambda: {"model": "host-model", "reasoning_effort": "low"},
    )
    unrelated = tmp_path / "unrelated-host-repo"
    (unrelated / ".git").mkdir(parents=True)
    unrelated_cfg = unrelated / ".copilot-extensions" / "agent-bridge" / "config.yaml"
    unrelated_cfg.parent.mkdir(parents=True)
    unrelated_cfg.write_text("acp_defaults:\n  model: wrong-unrelated-model\n", encoding="utf-8")

    controller = tmp_path / "controller-repo"
    (controller / ".git").mkdir(parents=True)
    ctrl_cfg = controller / ".copilot-extensions" / "agent-bridge" / "config.yaml"
    ctrl_cfg.parent.mkdir(parents=True)
    ctrl_cfg.write_text(
        "acp_defaults:\n  model: controller-model\n  reasoning_effort: high\n",
        encoding="utf-8",
    )

    target = SpawnTarget(
        type="ssh", cwd=str(unrelated), caller_worktree="affinity-worktree-id",
    )

    async def fake_resolve_controller(
        _target: Any, *, caller_session_id: str | None = None, affinity_id: str | None = None,
    ) -> str:
        return str(controller)

    monkeypatch.setattr("agent_bridge.venue_plugins.resolve_controller_cwd", fake_resolve_controller)

    async def scenario() -> None:
        hint_explicit = await resolve_local_repo_hint(
            target, local_cwd=str(unrelated), controller_cwd=str(controller), remote=True,
        )
        assert hint_explicit == str(controller)

        hint_resolved = await resolve_local_repo_hint(
            target, local_cwd=str(unrelated), controller_cwd=None, remote=True,
        )
        assert hint_resolved == str(controller)
        opts = await prepare_caller_acp_options({"preference_source": "caller-settings"}, hint_resolved)
        assert opts["repo_root"] == controller
        assert opts["caller_preferences"] == {
            "model": "controller-model", "reasoning_effort": "high",
        }

    _run(scenario())


def test_core_v2_acp_driver_passes_repo_root_and_caller_preferences(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_bridge.core_v2.acp_driver import (
        AcpDriverConfig,
        AcpSessionDriver,
        _default_acp_client_factory,
    )

    _clear_model_env(monkeypatch)
    monkeypatch.setattr(
        "agent_bridge.acp_client._host_copilot_model_settings",
        lambda: {"model": "host-model", "reasoning_effort": "low"},
    )
    repo = tmp_path / "v2-repo"
    (repo / ".git").mkdir(parents=True)
    repo_cfg = repo / ".copilot-extensions" / "agent-bridge" / "config.yaml"
    repo_cfg.parent.mkdir(parents=True)
    repo_cfg.write_text(
        "acp_defaults:\n  model: v2-repo-model\n  reasoning_effort: high\n",
        encoding="utf-8",
    )

    captured: list[AcpClient] = []

    def tracking_factory(**kwargs: Any) -> AcpClient:
        created = cast(AcpClient, _default_acp_client_factory(**kwargs))
        created.start_streams = AsyncMock()  # type: ignore[method-assign]
        created.new_session = AsyncMock(return_value="acp-v2-1")  # type: ignore[method-assign]
        captured.append(created)
        return created

    connected = SimpleNamespace(
        attachment=SimpleNamespace(client=SimpleNamespace(), hello=SimpleNamespace(child_pid=42)),
    )
    fake_streams = SimpleNamespace(
        reader=object(), writer=object(), aclose=AsyncMock(),
        on_transport_lost=None, on_child_exit=None,
    )
    driver = AcpSessionDriver(
        cast(Any, connected),
        AcpDriverConfig(cwd=str(repo)),
        acp_client_factory=tracking_factory,
        streams_opener=AsyncMock(return_value=fake_streams),
    )

    assert _run(driver.connect()) == "acp-v2-1"
    assert len(captured) == 1
    assert captured[0]._repo_root == repo
    assert captured[0]._resolve_caller_preferences() == {
        "model": "v2-repo-model", "reasoning_effort": "high",
    }


def test_core_v2_remote_venue_driver_resolves_controller_checkout_and_retains_remote_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_bridge.core_v2.acp_driver import (
        AcpDriverConfig,
        AcpSessionDriver,
        _default_acp_client_factory,
    )
    from agent_bridge.transport import SpawnTarget

    _clear_model_env(monkeypatch)
    monkeypatch.setattr(
        "agent_bridge.acp_client._host_copilot_model_settings",
        lambda: {"model": "host-model", "reasoning_effort": "low"},
    )
    unrelated_local = tmp_path / "same-path-as-remote"
    (unrelated_local / ".git").mkdir(parents=True)
    bad_cfg = unrelated_local / ".copilot-extensions" / "agent-bridge" / "config.yaml"
    bad_cfg.parent.mkdir(parents=True)
    bad_cfg.write_text("acp_defaults:\n  model: wrong-local-model\n", encoding="utf-8")

    controller = tmp_path / "controller-checkout"
    (controller / ".git").mkdir(parents=True)
    ctrl_cfg = controller / ".copilot-extensions" / "agent-bridge" / "config.yaml"
    ctrl_cfg.parent.mkdir(parents=True)
    ctrl_cfg.write_text(
        "acp_defaults:\n  model: remote-ctrl-model\n  reasoning_effort: high\n",
        encoding="utf-8",
    )

    seen_caller_sids: list[str | None] = []

    async def fake_resolve_controller(
        _target: Any, *, caller_session_id: str | None = None, affinity_id: str | None = None,
    ) -> str:
        seen_caller_sids.append(caller_session_id)
        if caller_session_id != "caller-sess-qualified":
            raise ValueError("missing caller_session_id for session-qualified owner")
        return str(controller)

    monkeypatch.setattr("agent_bridge.venue_plugins.resolve_controller_cwd", fake_resolve_controller)

    captured: list[AcpClient] = []
    seen_rpc_cwds: list[str] = []

    def tracking_factory(**kwargs: Any) -> AcpClient:
        created = cast(AcpClient, _default_acp_client_factory(**kwargs))
        created.start_streams = AsyncMock()  # type: ignore[method-assign]

        async def _new_session(*, cwd: str, mcp_servers: Any = None) -> str:
            seen_rpc_cwds.append(cwd)
            return "acp-v2-remote"

        setattr(created, "new_session", _new_session)
        captured.append(created)
        return created

    connected = SimpleNamespace(
        attachment=SimpleNamespace(client=SimpleNamespace(), hello=SimpleNamespace(child_pid=99)),
    )
    fake_streams = SimpleNamespace(
        reader=object(), writer=object(), aclose=AsyncMock(),
        on_transport_lost=None, on_child_exit=None,
    )
    ssh_target = SpawnTarget(type="ssh", host="remote-box", cwd=str(unrelated_local))
    driver = AcpSessionDriver(
        cast(Any, connected),
        AcpDriverConfig(
            cwd=str(unrelated_local),
            remote_venue=True,
            acp_defaults_target=ssh_target,
            caller_session_id="caller-sess-qualified",
        ),
        acp_client_factory=tracking_factory,
        streams_opener=AsyncMock(return_value=fake_streams),
    )

    assert _run(driver.connect()) == "acp-v2-remote"
    assert seen_caller_sids == ["caller-sess-qualified"]
    assert seen_rpc_cwds == [str(unrelated_local)]
    assert len(captured) == 1
    assert captured[0]._repo_root == controller
    assert captured[0]._resolve_caller_preferences() == {
        "model": "remote-ctrl-model", "reasoning_effort": "high",
    }


def test_invalid_acp_defaults_fail_closed_in_preparation_and_application(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_bridge.acp_defaults import AcpDefaultsConfigError, prepare_caller_acp_options

    _clear_model_env(monkeypatch)
    cfg_dir = tmp_path / "bad-bridge-cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(
        "agent_bridge.acp_client._host_copilot_model_settings",
        lambda: {"model": "host-model", "reasoning_effort": "low"},
    )
    (cfg_dir / "config.yaml").write_text("acp_defaults:\n  model: '   '\n", encoding="utf-8")

    with pytest.raises(AcpDefaultsConfigError):
        _run(prepare_caller_acp_options({"preference_source": "caller-settings"}, None))

    client = AcpClient()
    connection = MagicMock()
    connection.set_config_option = AsyncMock()
    client._connection = connection
    client._acp_session_id = "sess-bad-cfg"
    with pytest.raises(AcpDefaultsConfigError):
        _run(client._apply_model_config(_model_config_options()))


def test_hosted_local_command_uses_local_session_cwd_and_remote_recovery_forwards_caller_session_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_bridge.acp_defaults import resolve_local_repo_hint
    from agent_bridge.transport import SpawnTarget

    local_repo = tmp_path / "hosted-cmd-repo"
    (local_repo / ".git").mkdir(parents=True)
    controller_repo = tmp_path / "recovery-controller"
    (controller_repo / ".git").mkdir(parents=True)

    seen_calls: list[str | None] = []

    async def fake_resolve_controller(
        _target: Any, *, caller_session_id: str | None = None, affinity_id: str | None = None,
    ) -> str:
        seen_calls.append(caller_session_id)
        if caller_session_id != "recorded-caller-sid":
            raise ValueError("session-qualified owner requires recorded caller_session_id")
        return str(controller_repo)

    monkeypatch.setattr("agent_bridge.venue_plugins.resolve_controller_cwd", fake_resolve_controller)

    async def scenario() -> None:
        # Same-machine hosted command agent (remote=False) keeps local session cwd
        # without requiring controller context.
        cmd_target = SpawnTarget(type="command", cwd=str(local_repo))
        hosted_hint = await resolve_local_repo_hint(
            cmd_target, local_cwd=str(local_repo), controller_cwd=None, remote=False,
        )
        assert hosted_hint == str(local_repo)
        assert seen_calls == []

        # Remote recovery without controller_cwd forwards caller_session_id so
        # session-qualified caller_owner_ref resolves cleanly.
        remote_target = SpawnTarget(type="command", cwd="/workspaces/remote")
        recovery_hint = await resolve_local_repo_hint(
            remote_target,
            local_cwd="/workspaces/remote",
            controller_cwd=None,
            caller_session_id="recorded-caller-sid",
            remote=True,
        )
        assert recovery_hint == str(controller_repo)
        assert seen_calls == ["recorded-caller-sid"]

    _run(scenario())


def test_driver_acp_meta_classifies_boundaries_binds_caller_and_facade_builds_config(
    tmp_path: Path,
) -> None:
    from agent_bridge.acp_defaults import driver_acp_meta
    from agent_bridge.core_v2.facade import CoreV2SessionFacade
    from agent_bridge.core_v2.session_view import SessionRegistryStore, serialize_spawn_target
    from agent_bridge.core_v2.actor import SessionState
    from agent_bridge.transport import SpawnTarget

    local_cmd = SpawnTarget(type="command", cwd=str(tmp_path), spawn_command=["echo", "hi"])
    local_meta = driver_acp_meta({"target": serialize_spawn_target(local_cmd)}, str(tmp_path))
    assert local_meta["remote_venue"] is False
    assert local_meta["acp_defaults_target"].cwd == str(tmp_path)

    ssh_target = SpawnTarget(type="ssh", host="remote-host", cwd="/workspaces/app")
    remote_meta = driver_acp_meta(
        {
            "target": serialize_spawn_target(ssh_target),
            "caller_id": "caller-1",
            "caller_owner_ref": "box/repo/wt#sess-9",
            "caller_session_id": "sess-9",
        },
        "/workspaces/app",
    )
    assert remote_meta["remote_venue"] is True
    assert remote_meta["caller_session_id"] == "sess-9"
    bound = remote_meta["acp_defaults_target"]
    assert bound.venue is not None
    assert bound.caller_worktree is None or isinstance(bound.caller_worktree, str)

    # Facade _acp_driver_config_for round-trips a serialized target cleanly.
    registry = SessionRegistryStore(tmp_path / "reg.db")
    registry.upsert(
        session_id="v2-meta-1",
        venue_id="local:v2-meta-1",
        secret_hex="a" * 64,
        cwd=str(tmp_path),
        state=SessionState.IDLE,
        metadata={"target": serialize_spawn_target(local_cmd), "caller_session_id": "sess-1"},
    )
    facade = CoreV2SessionFacade(
        legacy_manager=SimpleNamespace(_db=None),
        engine=cast(Any, SimpleNamespace(get_actor=lambda _sid: None)),
        registry=registry,
        transport_factory=cast(Any, lambda _sid, _m: SimpleNamespace()),
        enabled=True,
    )
    cfg = facade._acp_driver_config_for("v2-meta-1")
    assert cfg.remote_venue is False
    assert cfg.caller_session_id == "sess-1"
    assert cfg.acp_defaults_target is not None


def test_core_v2_driver_adopt_skips_defaults_discovery_even_when_config_invalid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_bridge.core_v2.acp_driver import (
        AcpDriverConfig,
        AcpSessionDriver,
        _default_acp_client_factory,
    )

    _clear_model_env(monkeypatch)
    cfg_dir = tmp_path / "bad-cfg-adopt"
    cfg_dir.mkdir()
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(cfg_dir))
    (cfg_dir / "config.yaml").write_text("acp_defaults:\n  model: '   '\n", encoding="utf-8")

    def tracking_factory(**kwargs: Any) -> AcpClient:
        created = cast(AcpClient, _default_acp_client_factory(**kwargs))
        created.start_streams = AsyncMock()  # type: ignore[method-assign]
        created.adopt_session = MagicMock()  # type: ignore[method-assign]
        return created

    connected = SimpleNamespace(
        attachment=SimpleNamespace(client=SimpleNamespace(), hello=SimpleNamespace(child_pid=77)),
    )
    fake_streams = SimpleNamespace(
        reader=object(), writer=object(), aclose=AsyncMock(),
        on_transport_lost=None, on_child_exit=None,
    )
    driver = AcpSessionDriver(
        cast(Any, connected),
        AcpDriverConfig(cwd=str(tmp_path), acp_session_id="existing-acp-1"),
        acp_client_factory=tracking_factory,
        streams_opener=AsyncMock(return_value=fake_streams),
    )
    assert _run(driver.connect(adopt=True)) == "existing-acp-1"


def test_plain_ssh_launch_with_raw_caller_worktree_affinity_id_does_not_fail() -> None:
    from agent_bridge.acp_defaults import resolve_local_repo_hint
    from agent_bridge.transport import SpawnTarget

    # Plain SSH target without static plugin preparation: start_session copies
    # caller_id into caller_worktree without controller-origin metadata. Using
    # the REAL resolve_controller_cwd with affinity_id must return None cleanly
    # rather than raising "Venue controller context could not be verified".
    target = SpawnTarget(
        type="ssh", host="remote-box", cwd="/remote/ws", caller_worktree="wt-affinity-123",
    )
    hint = _run(
        resolve_local_repo_hint(
            target,
            local_cwd="/remote/ws",
            caller_session_id=None,
            affinity_id="wt-affinity-123",
            remote=True,
        )
    )
    assert hint is None


def test_driver_acp_meta_preserves_legacy_affinity_and_retains_explicit_validation() -> None:
    from agent_bridge.acp_defaults import driver_acp_meta, prepare_driver_acp_options
    from agent_bridge.core_v2.acp_driver import AcpDriverConfig, _default_acp_client_factory
    from agent_bridge.core_v2.session_view import serialize_spawn_target
    from agent_bridge.transport import SpawnTarget

    # 1. Legacy affinity shape: persisted plain-SSH target where caller_worktree
    # equals opaque caller_id with no owner or controller-origin metadata.
    legacy_ssh = SpawnTarget(
        type="ssh", host="remote-box", cwd="/remote/ws", caller_worktree="opaque-caller-wt",
    )
    legacy_meta = driver_acp_meta(
        {"target": serialize_spawn_target(legacy_ssh), "caller_id": "opaque-caller-wt"},
        "/remote/ws",
    )
    legacy_cfg = AcpDriverConfig(cwd="/remote/ws", **legacy_meta)
    opts = _run(prepare_driver_acp_options(legacy_cfg, _default_acp_client_factory))
    assert "repo_root" not in opts

    # 2. Explicit invalid caller_worktree (distinct from caller_id) still fails validation.
    explicit_bad = SpawnTarget(
        type="ssh", host="remote-box", cwd="/remote/ws", caller_worktree="not-a-valid-dir",
    )
    bad_meta = driver_acp_meta(
        {"target": serialize_spawn_target(explicit_bad), "caller_id": "other-caller"},
        "/remote/ws",
    )
    bad_cfg = AcpDriverConfig(cwd="/remote/ws", **bad_meta)
    with pytest.raises(RuntimeError, match="Venue controller context could not be verified"):
        _run(prepare_driver_acp_options(bad_cfg, _default_acp_client_factory))


def test_apply_model_config_sets_model_and_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {"model": "claude-opus-4.8", "reasoning_effort": "max"},
    )
    client = _apply_client()
    _run(client._apply_model_config(_model_config_options()))
    calls = {
        c.kwargs["config_id"]: c.kwargs["value"]
        for c in _mock_connection(client).set_config_option.call_args_list
    }
    assert calls == {"model": "claude-opus-4.8", "reasoning_effort": "max"}
    for c in _mock_connection(client).set_config_option.call_args_list:
        assert c.kwargs["session_id"] == "sess-1"


def test_apply_model_config_per_session_override_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    # The daemon's ambient resolution points one way; an explicit per-session
    # override (agent-bridge create --model/--effort) must win over it.
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {"model": "gpt-5.6-sol", "reasoning_effort": "high"},
    )
    client = AcpClient(model_override="claude-opus-4.8", effort_override="max")
    connection = MagicMock()
    connection.set_config_option = AsyncMock()
    client._connection = connection
    client._acp_session_id = "sess-1"
    _run(client._apply_model_config(_model_config_options()))
    calls = {
        c.kwargs["config_id"]: c.kwargs["value"]
        for c in _mock_connection(client).set_config_option.call_args_list
    }
    assert calls == {"model": "claude-opus-4.8", "reasoning_effort": "max"}


def test_apply_model_config_override_applies_without_ambient(monkeypatch: pytest.MonkeyPatch) -> None:
    # Even when the ambient env/host-settings resolution is empty, an explicit
    # per-session model override still applies.
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config", lambda: {},
    )
    client = AcpClient(model_override="claude-opus-4.8")
    connection = MagicMock()
    connection.set_config_option = AsyncMock()
    client._connection = connection
    client._acp_session_id = "sess-1"
    _run(client._apply_model_config(_model_config_options()))
    calls = {
        c.kwargs["config_id"]: c.kwargs["value"]
        for c in _mock_connection(client).set_config_option.call_args_list
    }
    assert calls == {"model": "claude-opus-4.8"}


def test_apply_model_config_skips_when_already_current(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {"model": "gpt-5.6-sol", "reasoning_effort": "high"},
    )
    client = _apply_client()
    _run(client._apply_model_config(_model_config_options()))
    _mock_connection(client).set_config_option.assert_not_awaited()


def test_apply_model_config_skips_unoffered_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {"model": "gpt-9-imaginary"},
    )
    client = _apply_client()
    _run(client._apply_model_config(_model_config_options()))
    _mock_connection(client).set_config_option.assert_not_awaited()


def test_apply_model_config_skips_unadvertised_option(monkeypatch: pytest.MonkeyPatch) -> None:
    # Agent advertises only 'model'; effort resolves but is not offered.
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {"model": "claude-opus-4.8", "reasoning_effort": "max"},
    )
    client = _apply_client()
    only_model = [_model_config_options()[0]]
    _run(client._apply_model_config(only_model))
    calls = [c.kwargs["config_id"] for c in _mock_connection(client).set_config_option.call_args_list]
    assert calls == ["model"]


def test_apply_model_config_noop_when_nothing_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config", lambda: {},
    )
    client = _apply_client()
    _run(client._apply_model_config(_model_config_options()))
    _mock_connection(client).set_config_option.assert_not_awaited()


def test_apply_model_config_degrade_safe_on_rpc_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {"model": "claude-opus-4.8"},
    )
    client = _apply_client()
    _mock_connection(client).set_config_option = AsyncMock(side_effect=RuntimeError("boom"))
    # Must not raise -- a failed model set never breaks the session.
    _run(client._apply_model_config(_model_config_options()))


def _capture_client(events: list[tuple[str, dict[str, Any]]]) -> AcpClient:
    client = AcpClient(on_event=lambda et, d: events.append((et, d)))
    connection = MagicMock()
    options = _model_config_options()

    def configure(
        *, config_id: str, session_id: str, value: str,
    ) -> SetSessionConfigOptionResponse:
        for option in options:
            if option["id"] == config_id:
                option["currentValue"] = value
        return SetSessionConfigOptionResponse.model_validate({"configOptions": [
            {**option, "name": option["id"], "options": [
                {**choice, "name": choice["value"]} for choice in option["options"]
            ]} for option in options
        ]})

    connection.set_config_option = AsyncMock(side_effect=configure)
    client._connection = connection
    client._acp_session_id = "sess-1"
    return client


def test_apply_model_config_emits_applied_model_for_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The applied model must be surfaced (routed to usage_model -> status) so the
    # dispatched agent's model is VERIFIABLE, not set-and-hope (#790/#1274).
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {"model": "claude-opus-4.8", "reasoning_effort": "max"},
    )
    events: list[tuple[str, dict[str, Any]]] = []
    client = _capture_client(events)
    _run(client._apply_model_config(_model_config_options()))
    kinds = [e[0] for e in events]
    assert "usage_update" in kinds
    usage = next(d for et, d in events if et == "usage_update")
    assert usage == {"model": "claude-opus-4.8"}
    applied = next(d for et, d in events if et == "model_applied")
    assert applied == {"model": "claude-opus-4.8", "reasoning_effort": "max"}
    assert "model_fallback" not in kinds


@pytest.mark.parametrize(
    ("config_id", "requested", "actual"),
    [("model", "claude-opus-4.8", "gpt-5.6-sol"),
     ("reasoning_effort", "max", "high")],
)
def test_apply_model_config_does_not_claim_unchanged_readback(
    monkeypatch: pytest.MonkeyPatch, config_id: str, requested: str, actual: str,
) -> None:
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {config_id: requested},
    )
    events: list[tuple[str, dict[str, Any]]] = []
    client = _capture_client(events)
    _mock_connection(client).set_config_option = AsyncMock(
        return_value=SimpleNamespace(config_options=_model_config_options()),
    )
    _run(client._apply_model_config(_model_config_options()))
    assert not any(kind in {"usage_update", "model_applied"} for kind, _ in events)
    fallback = next(data for kind, data in events if kind == "model_fallback")
    assert fallback["fallbacks"] == [{
        "config": config_id, "requested": requested,
        "reason": "not-confirmed", "actual": actual,
    }]


@pytest.mark.parametrize(
    "response",
    [None, {}, {"configOptions": None}, {"configOptions": "unavailable"}],
)
def test_apply_model_config_requires_readback_before_claiming_success(
    monkeypatch: pytest.MonkeyPatch, response: Any,
) -> None:
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {"model": "claude-opus-4.8"},
    )
    events: list[tuple[str, dict[str, Any]]] = []
    client = _capture_client(events)
    _mock_connection(client).set_config_option = AsyncMock(return_value=response)
    _run(client._apply_model_config(_model_config_options()))
    assert not any(kind in {"usage_update", "model_applied"} for kind, _ in events)
    fallback = next(data for kind, data in events if kind == "model_fallback")
    assert fallback["fallbacks"] == [{
        "config": "model", "requested": "claude-opus-4.8",
        "reason": "readback-unavailable",
    }]


def test_apply_model_config_rechecks_model_after_effort_readback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {"model": "claude-opus-4.8", "reasoning_effort": "max"},
    )
    events: list[tuple[str, dict[str, Any]]] = []
    client = _capture_client(events)
    selected = _model_config_options()
    selected[0]["currentValue"] = "claude-opus-4.8"
    reverted = _model_config_options()
    reverted[1]["currentValue"] = "max"
    _mock_connection(client).set_config_option = AsyncMock(side_effect=[
        {"configOptions": selected}, {"configOptions": reverted},
    ])
    _run(client._apply_model_config(_model_config_options()))
    assert not any(kind == "usage_update" for kind, _ in events)
    assert next(data for kind, data in events if kind == "model_applied") == {
        "reasoning_effort": "max",
    }
    fallback = next(data for kind, data in events if kind == "model_fallback")
    assert fallback["fallbacks"] == [{
        "config": "model", "requested": "claude-opus-4.8",
        "reason": "not-confirmed", "actual": "gpt-5.6-sol",
    }]


@pytest.mark.parametrize("policy", ["caller-settings", "target-settings"])
@pytest.mark.parametrize("response", [None, RuntimeError("unverified mutation")])
def test_apply_model_config_invalidates_claims_after_unverified_mutation(
    monkeypatch: pytest.MonkeyPatch, policy: str, response: Any,
) -> None:
    desired = {"model": "claude-opus-4.8", "reasoning_effort": "max"}
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config", lambda: desired,
    )
    events: list[tuple[str, dict[str, Any]]] = []
    client = _capture_client(events)
    client.preference_source = policy
    client.target_preferences = {"status": "resolved", "values": desired}
    selected = _model_config_options()
    selected[0]["currentValue"] = desired["model"]
    _mock_connection(client).set_config_option = AsyncMock(side_effect=[
        {"configOptions": selected}, response,
    ])
    if policy == "target-settings":
        with pytest.raises(PreferenceApplicationError):
            _run(client._apply_model_config(_model_config_options()))
    else:
        _run(client._apply_model_config(_model_config_options()))
    assert not any(kind in {"usage_update", "model_applied"} for kind, _ in events)
    fallback = next(data for kind, data in events if kind == "model_fallback")
    assert any(
        item["config"] == "model" and item["reason"] == "readback-unavailable"
        for item in fallback["fallbacks"]
    )


def test_apply_model_config_already_current_still_records(monkeypatch: pytest.MonkeyPatch) -> None:
    # current == desired: no RPC, but still recorded/emitted so status shows it.
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {"model": "gpt-5.6-sol"},
    )
    events: list[tuple[str, dict[str, Any]]] = []
    client = _capture_client(events)
    _run(client._apply_model_config(_model_config_options()))
    _mock_connection(client).set_config_option.assert_not_awaited()
    usage = next(d for et, d in events if et == "usage_update")
    assert usage == {"model": "gpt-5.6-sol"}


def test_apply_model_config_emits_loud_fallback_when_unoffered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A silent downgrade must not hide: a requested-but-unoffered model emits a
    # visible model_fallback event (lands in the event log) and NO applied model.
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {"model": "gpt-9-imaginary"},
    )
    events: list[tuple[str, dict[str, Any]]] = []
    client = _capture_client(events)
    _run(client._apply_model_config(_model_config_options()))
    _mock_connection(client).set_config_option.assert_not_awaited()
    kinds = [e[0] for e in events]
    assert "usage_update" not in kinds
    assert "model_applied" not in kinds
    fb = next(d for et, d in events if et == "model_fallback")
    assert fb["fallbacks"][0]["config"] == "model"
    assert fb["fallbacks"][0]["reason"] == "not-offered"
    assert fb["fallbacks"][0]["requested"] == "gpt-9-imaginary"


def test_new_session_reports_substep_timings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {"model": "claude-opus-4.8"},
    )
    client = _apply_client()
    _mock_connection(client).new_session = AsyncMock(
        return_value=SimpleNamespace(
            session_id="sess-new",
            config_options=_model_config_options(),
        )
    )
    timings: list[tuple[str, float]] = []

    sid = _run(
        client.new_session(
            cwd="/tmp/repo",
            timing_callback=lambda label, elapsed: timings.append((label, elapsed)),
        )
    )

    assert sid == "sess-new"
    labels = [label for label, _elapsed in timings]
    assert labels == [
        "session_new_mcp_build",
        "session_new_rpc",
        "session_new_model_config",
    ]
    assert all(elapsed >= 0 for _label, elapsed in timings)


def test_load_session_reports_substep_timings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {"model": "claude-opus-4.8"},
    )
    client = _apply_client()
    _mock_connection(client).load_session = AsyncMock(
        return_value=SimpleNamespace(config_options=_model_config_options())
    )
    timings: list[tuple[str, float]] = []

    _run(
        client.load_session(
            cwd="/tmp/repo",
            session_id="sess-load",
            timing_callback=lambda label, elapsed: timings.append((label, elapsed)),
        )
    )

    labels = [label for label, _elapsed in timings]
    assert labels == [
        "session_load_mcp_build",
        "session_load_rpc",
        "session_load_model_config",
    ]
    assert all(elapsed >= 0 for _label, elapsed in timings)


# --- _terminate_process_tree: delegates to procgroup on Windows (#4031) -----

from unittest.mock import patch  # noqa: E402

from agent_bridge.acp_client import _terminate_process_tree  # noqa: E402


def test_terminate_process_tree_delegates_to_windows_helper_on_win32() -> None:
    """The graceful-then-forceful Windows kill logic lives once in
    procgroup.terminate_windows_tree (shared with transport.AgentProcess.kill);
    this pins that _terminate_process_tree still delegates to it on win32."""
    proc = MagicMock()
    proc.wait = AsyncMock(return_value=0)

    with patch("agent_bridge.acp_client.sys") as mock_sys, \
         patch("agent_bridge.acp_client.terminate_windows_tree", AsyncMock()) as mock_win:
        mock_sys.platform = "win32"
        asyncio.run(_terminate_process_tree(proc))

    mock_win.assert_awaited_once_with(proc)


def test_terminate_process_tree_posix_unchanged() -> None:
    """POSIX already sends SIGTERM to the process group before escalating --
    unaffected by the Windows-only shared helper."""
    proc = MagicMock()
    proc.wait = AsyncMock(return_value=0)

    with patch("agent_bridge.acp_client.sys") as mock_sys, \
         patch("agent_bridge.acp_client.safe_killpg", return_value=True) as mock_killpg, \
         patch("agent_bridge.acp_client.terminate_windows_tree", AsyncMock()) as mock_win:
        mock_sys.platform = "linux"
        asyncio.run(_terminate_process_tree(proc))

    mock_killpg.assert_called_once()
    mock_win.assert_not_awaited()
