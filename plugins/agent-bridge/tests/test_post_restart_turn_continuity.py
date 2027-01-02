"""Regression tests for post-restart resumed-session false cancellation and untracked activity."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from acp.schema import (
    AgentMessageChunk,
    AgentThoughtChunk,
    ContentToolCallContent,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
)

from agent_bridge.acp_agent import BridgeAgent
from agent_bridge.acp_client import AcpClient
from agent_bridge.acp_turn_continuity import (
    MAX_SAFE_JS_INT,
    _MAX_UNTRACKED_TEXT_CHARS,
    OutOfTurnTracker,
    UntrackedTurnRecord,
    allocate_reattach_request_id,
    flush_superseded_out_of_turn,
    persist_untracked_turn_legacy,
    persist_untracked_turn_v2,
    probe_host_next_request_id,
)
from agent_bridge.attention_wait import evaluate_owned_attention
from agent_bridge.core_v2.actor_types import SessionState
from agent_bridge.core_v2.session_view import SessionRegistryStore
from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.models import AttentionReason
from agent_bridge.render import StreamRenderer
from agent_bridge.result_snapshot import _latest_result, _TextBudget
from agent_bridge.session_activity import (
    evaluate_session_quiescence,
    restore_client_activity_from_event_log,
)
from agent_bridge.session_host.acp_adapter import open_acp_streams
from agent_bridge.session_observations import _KINDS as OBSERVATION_KINDS
from agent_remote_driver.session_host.client import SessionHostClient
from agent_remote_driver.session_host.host import SessionHost


def _msg(text: str) -> AgentMessageChunk:
    return AgentMessageChunk(
        session_update="agent_message_chunk",
        content=TextContentBlock(type="text", text=text),
    )


class _ScriptedStdin:
    """Minimal asyncio.StreamWriter-compatible stdin feeding JSON-RPC lines to _ScriptedChild."""

    def __init__(self, on_line: Any) -> None:
        self._buf = b""
        self._on_line = on_line

    def write(self, data: bytes) -> None:
        self._buf += data
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            if line.strip():
                self._on_line(line)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        return None


class _ScriptedChild:
    """In-memory ACP child process speaking NDJSON JSON-RPC over asyncio streams."""

    def __init__(self) -> None:
        self.pid: int | None = 42424
        self._returncode: int | None = None
        self._stdout_reader = asyncio.StreamReader(limit=1024 * 1024)
        self.stdout: asyncio.StreamReader | None = self._stdout_reader
        self.received: list[dict[str, Any]] = []
        self._received_event = asyncio.Event()
        self._done = asyncio.Event()
        self.stdin: asyncio.StreamWriter | None = _ScriptedStdin(self._on_stdin_line)  # type: ignore[assignment]

    async def start(self) -> None:
        return None

    def _on_stdin_line(self, line: bytes) -> None:
        try:
            msg = json.loads(line.decode("utf-8"))
        except ValueError:
            return
        self.received.append(msg)
        self._received_event.set()
        if isinstance(msg, dict) and msg.get("method") == "initialize" and "id" in msg:
            self.send_json({
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": {
                    "protocolVersion": 1,
                    "agentCapabilities": {"loadSession": True},
                    "agentInfo": {"name": "scripted-copilot", "version": "1.0.0"},
                },
            })

    def send_json(self, obj: dict[str, Any]) -> None:
        self._stdout_reader.feed_data((json.dumps(obj) + "\n").encode("utf-8"))

    async def wait_for_method(self, method: str, *, count: int = 1, timeout: float = 5.0) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            matches = [m for m in self.received if isinstance(m, dict) and m.get("method") == method]
            if len(matches) >= count:
                return matches[count - 1]
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError(f"Did not observe {count}x {method!r}; got {self.received!r}")
            self._received_event.clear()
            await asyncio.wait_for(self._received_event.wait(), timeout=remaining)

    @property
    def returncode(self) -> int | None:
        return self._returncode

    def kill(self) -> None:
        self._returncode = -9
        self._done.set()
        self._stdout_reader.feed_eof()

    async def wait(self) -> int:
        await self._done.wait()
        return self._returncode or 0

    async def aclose(self) -> None:
        self._returncode = 0
        self._done.set()
        self._stdout_reader.feed_eof()


@pytest.mark.asyncio
async def test_reattach_seeds_host_request_id_and_isolates_stale_cancel_response() -> None:
    """Real SessionHost + ClientSideConnection: stale id=1 cancel never cancels post-reattach turn."""
    child = _ScriptedChild()
    await child.start()
    host = SessionHost(child, nonce="abc123", unexpected_reap_seconds=0.0)
    port = await host.serve("127.0.0.1", 0)
    try:
        # Frontend 1 attaches, initializes (id=0), and sends prompt (id=1), then disconnects
        # before the child answers id=1 (simulating a daemon restart mid-turn).
        sock1 = await SessionHostClient.connect(port=port)
        await sock1.attach(0, nonce=b"abc123")
        streams1 = await open_acp_streams(sock1)
        client1 = AcpClient()
        await client1.start_streams(streams1.reader, streams1.writer, child_pid=child.pid)
        client1.adopt_session("native-s1")
        async def _send1() -> dict[str, Any]:
            return await client1.send_prompt("interrupted turn")

        turn1_task = asyncio.create_task(_send1())
        prompt1 = await child.wait_for_method("session/prompt", count=1)
        assert prompt1["id"] == 1

        # Frontend 1 disconnects (daemon restart); child stays alive in SessionHost.
        await streams1.aclose()
        await sock1.close()
        turn1_task.cancel()
        try:
            await turn1_task
        except BaseException:
            pass
        await client1.shutdown()

        # Host tracked the high-water request ID (>= 2) and exposes it via inspect().
        sock2 = await SessionHostClient.connect(port=port)
        hello2 = await sock2.attach(0, nonce=b"abc123")
        host_next_id = await probe_host_next_request_id(sock2)
        assert host_next_id is not None and host_next_id >= 2

        events2: list[tuple[str, dict[str, Any]]] = []
        streams2 = await open_acp_streams(sock2)
        client2 = AcpClient(on_event=lambda et, d: events2.append((et, dict(d))))
        client2.seed_reattach_request_id(
            allocate_reattach_request_id(host_next_id, floor=hello2.max_seq + 1)
        )
        client2.adopt_session("native-s1")
        await client2.start_streams(streams2.reader, streams2.writer, child_pid=child.pid)
        client2.adopt_session("native-s1")

        async def _send2() -> dict[str, Any]:
            return await client2.send_prompt("continuation prompt")

        # Frontend 2 submits the continuation prompt; its JSON-RPC id does NOT collide with id=1.
        turn2_task = asyncio.create_task(_send2())
        prompt2 = await child.wait_for_method("session/prompt", count=2)
        assert prompt2["id"] != prompt1["id"]
        assert prompt2["id"] >= host_next_id

        # Now the stale cancel response for Frontend 1's id=1 drains from the child!
        child.send_json({
            "jsonrpc": "2.0",
            "id": prompt1["id"],
            "result": {"stopReason": "cancelled"},
        })
        await asyncio.sleep(0.05)
        # Turn 2 MUST still be running (NOT falsely cancelled!).
        assert not turn2_task.done()
        stale_events = [
            d for et, d in events2
            if et == "untracked_activity" and d.get("status") == "stale_response"
        ]
        assert len(stale_events) == 1
        assert stale_events[0]["stop_reason"] == "cancelled"
        assert stale_events[0]["attributed"] is False

        # Child streams Turn 2's real output and completes with end_turn.
        child.send_json({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "native-s1",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Finished continuation work."},
                },
            },
        })
        child.send_json({
            "jsonrpc": "2.0",
            "id": prompt2["id"],
            "result": {"stopReason": "end_turn"},
        })
        result2 = await asyncio.wait_for(turn2_task, timeout=5.0)
        assert result2["stop_reason"] == "end_turn"
        assert "Finished continuation work." in result2["response_text"]

        await client2.shutdown()
        await streams2.aclose()
        await sock2.close()
    finally:
        await child.aclose()
        await host.close()


@pytest.mark.asyncio
async def test_session_host_latches_unreliable_on_duplicate_inflight_request_id() -> None:
    """If a pre-upgrade frontend collides with an in-flight prompt ID, Host fails closed."""
    child = _ScriptedChild()
    await child.start()
    host = SessionHost(child, nonce="dup123", unexpected_reap_seconds=0.0)
    port = await host.serve("127.0.0.1", 0)
    try:
        host._observe_frame(
            b'{"jsonrpc":"2.0","id":1,"method":"session/prompt","params":{}}\n',
            to_child=True,
        )
        assert host._turn_in_flight is True
        assert host._turn_tracking_reliable is True
        assert host._next_client_request_id == 2

        # Any collided request (even non-prompt initialize with id=1) must fail closed.
        host._observe_frame(
            b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n',
            to_child=True,
        )
        assert host._turn_tracking_reliable is False
        # Even after a response for id=1 arrives, Host still refuses to guess idle.
        host._observe_frame(
            b'{"jsonrpc":"2.0","id":1,"result":{"stopReason":"cancelled"}}\n',
            to_child=False,
        )
        assert host._turn_in_flight is True

        # v1 PONG includes next_client_request_id; _inspection_snapshot (shared with v2) keeps exact keys.
        assert "next_client_request_id" not in host._inspection_snapshot()
        sock = await SessionHostClient.connect(port=port)
        await sock.attach(0, nonce=b"dup123")
        observed = await sock.inspect(timeout=2.0)
        assert observed["state"] == "responsive"
        assert observed["snapshot"]["next_client_request_id"] == 2
        assert observed["snapshot"]["turn_tracking_reliable"] is False
        await sock.close()
    finally:
        await child.aclose()
        await host.close()


def test_allocate_reattach_request_id_fallback_is_monotonic_and_js_safe() -> None:
    """Fallback seeding without Host high-water mark stays monotonic and JS-safe."""
    # Host-authoritative path takes precedence deterministically.
    assert allocate_reattach_request_id(42, floor=10) == 42
    assert allocate_reattach_request_id(42, floor=100) == 100

    # Pre-upgrade Host fallback produces strictly increasing JS-safe positive ints.
    first = allocate_reattach_request_id(None, floor=5)
    second = allocate_reattach_request_id(None, floor=5)
    assert 100_000_000 <= first < second < MAX_SAFE_JS_INT


@pytest.mark.asyncio
async def test_coalesced_stale_cancel_never_closes_active_out_of_turn_run() -> None:
    """Real ClientSideConnection: stale cancel during out-of-turn output never aborts or mislabels it."""
    child = _ScriptedChild()
    await child.start()
    host = SessionHost(child, nonce="oot123", unexpected_reap_seconds=0.0)
    port = await host.serve("127.0.0.1", 0)
    try:
        sock = await SessionHostClient.connect(port=port)
        await sock.attach(0, nonce=b"oot123")
        streams = await open_acp_streams(sock)
        events: list[tuple[str, dict[str, Any]]] = []
        persisted: list[UntrackedTurnRecord] = []

        def _record(rec: UntrackedTurnRecord) -> int:
            persisted.append(rec)
            return 6

        client = AcpClient(on_event=lambda et, d: events.append((et, dict(d))))
        client._out_of_turn_settle_delay = 0.08
        client.set_untracked_turn_recorder(_record)
        client.adopt_session("native-oot")
        await client.start_streams(streams.reader, streams.writer, child_pid=child.pid)
        client.adopt_session("native-oot")

        # Coalesced: native message chunk + uncorrelated stale cancel response + continuation chunk.
        child.send_json({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "native-oot",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Info: Operation cancelled by user\n"},
                },
            },
        })
        child.send_json({
            "jsonrpc": "2.0",
            "id": 99999,
            "result": {"stopReason": "cancelled"},
        })
        child.send_json({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "native-oot",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "I'm checking how... Final answer."},
                },
            },
        })
        await asyncio.sleep(0.22)

        assert len(persisted) == 1
        assert "Final answer." in persisted[0].response_text
        assert persisted[0].stop_reason == "unknown"

        # Event sequence ends with untracked_activity -> turn_complete(untracked=True, unknown) -> idle.
        completed_evt = [
            d for et, d in events
            if et == "untracked_activity" and d.get("status") == "completed"
        ]
        assert len(completed_evt) == 1
        assert completed_evt[0]["turn_index"] == 6
        assert completed_evt[0]["persisted"] is True
        tc_events = [d for et, d in events if et == "turn_complete"]
        assert len(tc_events) == 1
        assert tc_events[0]["stop_reason"] == "unknown"
        assert tc_events[0]["untracked"] is True
        assert tc_events[0]["turn_index"] == 6
        assert events[-1] == ("session_state_changed", {"status": "idle"})

        await client.shutdown()
        await streams.aclose()
        await sock.close()
    finally:
        await child.aclose()
        await host.close()


@pytest.mark.asyncio
async def test_out_of_turn_holds_across_root_tool_call_and_ignores_subagent_tools() -> None:
    """Out-of-turn bracket stays open while a root tool call runs and settles once complete."""
    events: list[tuple[str, dict[str, Any]]] = []
    client = AcpClient(on_event=lambda et, d: events.append((et, dict(d))))
    client._host_mode = True
    client._connection = SimpleNamespace()  # type: ignore[assignment]
    client._host_transport_alive = True
    client._out_of_turn_settle_delay = 0.05

    client._handle_session_update(_msg("I'm checking how ..."))
    client._handle_session_update(ToolCallStart(
        session_update="tool_call",
        tool_call_id="tc-root-1",
        title="bash",
        kind="execute",
        status="pending",
        raw_input={"command": "echo hi"},
    ))
    # Even past settle_delay, the active root tool call prevents premature idle!
    await asyncio.sleep(0.12)
    assert client._out_of_turn_open is True
    assert not any(et == "session_state_changed" and d.get("status") == "idle" for et, d in events)

    # Complete the root tool call and emit final answer.
    client._handle_session_update(ToolCallProgress(
        session_update="tool_call_update",
        tool_call_id="tc-root-1",
        status="completed",
        content=[ContentToolCallContent(type="content", content=TextContentBlock(type="text", text="hi"))],
    ))
    client._handle_session_update(_msg("Done."))
    await asyncio.sleep(0.12)

    assert client._out_of_turn_open is False
    assert events[-1] == ("session_state_changed", {"status": "idle"})
    assert any(et == "untracked_activity" and d.get("tool_calls") == 1 for et, d in events)
    assert any(et == "turn_complete" and d.get("untracked") is True for et, d in events)


@pytest.mark.asyncio
async def test_out_of_turn_generation_prevents_old_timer_from_closing_new_bracket() -> None:
    """A stale timer callback for generation N never closes generation N+1."""
    events: list[tuple[str, dict[str, Any]]] = []
    tracker = OutOfTurnTracker(settle_delay=1.0)
    tracker.note_content("message", "first", emit=lambda et, d: events.append((et, d)), on_fire=lambda _g: None)
    gen1 = tracker._generation
    tracker.cancel(reason="superseded_by_turn", emit=lambda et, d: events.append((et, d)), persist_record=None)
    tracker.note_content("message", "second", emit=lambda et, d: events.append((et, d)), on_fire=lambda _g: None)
    assert tracker._generation > gen1

    # Firing stale gen1 timer must be ignored completely.
    tracker.on_settle_timer(
        gen1,
        is_busy=lambda: False,
        is_running=lambda: True,
        emit=lambda et, d: events.append((et, d)),
        on_fire=lambda _g: None,
        persist_record=None,
    )
    assert tracker.open is True
    assert not any(et == "session_state_changed" and d.get("status") == "idle" for et, d in events)
    tracker.cancel(reason="load")


@pytest.mark.asyncio
async def test_persist_untracked_turn_legacy_and_v2_and_result_snapshot_and_attention_wait(
    tmp_path: Path,
) -> None:
    """Persist-before-publish records untracked run cleanly in both legacy and v2, replacing cancelled as latest."""
    db = Database(tmp_path / "sessions.db")
    try:
        sid = "sess-reattach-legacy"
        db.create_session(sid, "container-worker", "container:w1", "/workspaces/app", "local", "idle", 100.0)
        # Turn 0 ended cancelled with empty response; gap to turn 5 mirrors restarted session history.
        db.create_turn(sid, 5, "continuation prompt", 101.0)
        db.update_turn(sid, 5, response_text="", stop_reason="cancelled", completed_at=101.1)

        event_log = EventLog(session_id=sid, db=db)
        event_log.append("turn_complete", {"turn_index": 5, "stop_reason": "cancelled"})
        event_log.append("session_state_changed", {"status": "idle"})

        # Simulate stale in-memory turn_count lagging behind DB max(turn_index)=5.
        fake_session = SimpleNamespace(session_id=sid, turn_count=2, event_log=event_log, client=None)
        record = UntrackedTurnRecord(
            started_at=102.0,
            completed_at=820.0,
            response_text="Complete 12-minute final answer.",
            thought_text="checked state",
            tool_calls=[{"tool_call_id": "t1", "title": "bash", "status": "completed"}],
            stop_reason="unknown",
            stop_reason_source="quiescence",
            message_chunks=2,
            thought_chunks=1,
            tool_call_count=1,
        )
        idx = persist_untracked_turn_legacy(db, fake_session, record)
        assert idx == 6
        assert fake_session.turn_count == 7

        # Latest completed turn in result_snapshot now reflects the untracked run (partial, unknown, real text),
        # NOT the empty cancelled turn 5!
        field, _ = _latest_result(db, sid, _TextBudget(limit=8000))
        assert field.availability == "partial"
        assert field.value is not None
        assert field.value["turn_index"] == 6
        assert field.value["stop_reason"] == "unknown"
        assert "Complete 12-minute final answer." in field.value["text"]

        # Read-only database refuses writes cleanly without claiming persistence.
        ro_db = SimpleNamespace(read_only=True)
        assert persist_untracked_turn_legacy(ro_db, fake_session, record) is None

        # Advancing cursor past the initial cancel wakes attention_wait on the untracked turn_complete!
        event_log.append("untracked_activity", {"status": "completed", "stop_reason": "unknown", "turn_index": 6})
        event_log.append("turn_complete", {"stop_reason": "unknown", "untracked": True, "turn_index": 6})
        event_log.append("session_state_changed", {"status": "idle"})
        db.flush()

        session_stub = SimpleNamespace(
            session_id=sid,
            name="container-worker",
            status=SimpleNamespace(value="idle"),
            event_log=event_log,
            client=None,
            turn_count=7,
            target=SimpleNamespace(worktree_id=None, project=None, agent_name=None, type="local"),
            successor_id=None,
        )
        first_wait = evaluate_owned_attention(
            db=db,
            session=session_stub,  # type: ignore[arg-type]
            requested_ref=sid,
            reasons=[AttentionReason.TURN_CANCELLED, AttentionReason.TURN_COMPLETE],
            position=None,
        )
        assert first_wait.settled is True
        assert first_wait.reason == AttentionReason.TURN_CANCELLED

        second_wait = evaluate_owned_attention(
            db=db,
            session=session_stub,  # type: ignore[arg-type]
            requested_ref=sid,
            reasons=[AttentionReason.TURN_CANCELLED, AttentionReason.TURN_COMPLETE],
            position=first_wait.position,
        )
        assert second_wait.settled is True
        assert second_wait.reason == AttentionReason.TURN_COMPLETE

        # Core v2 path: allocates through SessionRegistryStore and persists into shared turns.
        reg = SessionRegistryStore(tmp_path / "v2.db")
        try:
            sid_v2 = "sess-reattach-v2"
            db.create_session(sid_v2, "v2-worker", "container:w2", "/workspaces/app", "local", "idle", 200.0)
            reg.upsert(
                session_id=sid_v2,
                venue_id="local",
                secret_hex="ab" * 32,
                cwd="/workspaces/app",
                state=SessionState.IDLE,
                metadata={"name": "v2-worker"},
            )
            t0, _ = reg.allocate_turn_index(sid_v2, prompt="first")
            assert t0 == 0
            v2_idx = persist_untracked_turn_v2(reg, db, sid_v2, record)
            assert v2_idx == 1
            # Next explicit v2 turn gets index 2 (never collides with persisted untracked turn 1!).
            t2, _ = reg.allocate_turn_index(sid_v2, prompt="next")
            assert t2 == 2
            row_v2 = db.get_turn(sid_v2, 1)
            assert row_v2 is not None
            assert row_v2["stop_reason"] == "unknown"
            assert "Complete 12-minute final answer." in row_v2["response_text"]
        finally:
            reg.close()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_prompt_scoped_forwarder_ignores_synthetic_untracked_turn_complete() -> None:
    """BridgeAgent._forward_events ignores untracked turn_complete and waits for its own turn."""
    log = EventLog(session_id="s-fwd")
    start_cursor = log.latest_id
    log.append("turn_complete", {"stop_reason": "unknown", "untracked": True})
    log.append("agent_message", {"text": "real turn reply"})
    log.append("turn_complete", {"stop_reason": "end_turn"})

    agent_cls: Any = BridgeAgent
    agent: Any = agent_cls(session_manager=SimpleNamespace())
    session = SimpleNamespace(event_log=log, _prompt_task=None)
    stop = await agent._forward_events(session, "s-fwd", start_cursor)
    assert stop == "end_turn"


@pytest.mark.asyncio
async def test_host_latches_unreliable_when_prompt_reuses_inflight_non_prompt_id() -> None:
    """Host detects collision when session/prompt reuses an in-flight non-prompt request ID."""
    child = _ScriptedChild()
    await child.start()
    host = SessionHost(child, nonce="nonp123", unexpected_reap_seconds=0.0)
    await host.serve("127.0.0.1", 0)
    try:
        host._observe_frame(
            b'{"jsonrpc":"2.0","id":1,"method":"session/load","params":{}}\n',
            to_child=True,
        )
        host._observe_frame(
            b'{"jsonrpc":"2.0","id":1,"method":"session/prompt","params":{}}\n',
            to_child=True,
        )
        assert host._turn_tracking_reliable is False
        # Response for session/load(id=1) must NOT clear turn_in_flight!
        host._observe_frame(
            b'{"jsonrpc":"2.0","id":1,"result":{}}\n',
            to_child=False,
        )
        assert host._turn_in_flight is True
    finally:
        await child.aclose()
        await host.close()


@pytest.mark.asyncio
async def test_back_to_back_turn_end_then_session_idle_settles_two_separate_untracked_runs() -> None:
    """Explicit root session.idle settles an open bracket even after assistant.turn_end cleared active flag."""
    events: list[tuple[str, dict[str, Any]]] = []
    persisted: list[UntrackedTurnRecord] = []
    client = AcpClient(on_event=lambda et, d: events.append((et, dict(d))))
    client._acp_session_id = "native-sep"
    client._out_of_turn_settle_delay = 5.0
    def _record_sep(rec: UntrackedTurnRecord) -> int:
        persisted.append(rec)
        return len(persisted) - 1

    client.set_untracked_turn_recorder(_record_sep)

    for text in ("first", "second"):
        client._subagent_attr.handle_raw_event({"sessionId": "native-sep", "type": "assistant.turn_start", "data": {}})
        client._handle_session_update(_msg(text))
        client._subagent_attr.handle_raw_event({"sessionId": "native-sep", "type": "assistant.turn_end", "data": {}})
        client._subagent_attr.handle_raw_event({"sessionId": "native-sep", "type": "session.idle", "data": {}})

    assert [rec.response_text for rec in persisted] == ["first", "second"]
    assert all(rec.stop_reason_source == "native_idle" for rec in persisted)


@pytest.mark.asyncio
async def test_retroactive_subagent_text_stripped_from_root_untracked_turn() -> None:
    """Sub-agent-only out-of-turn output is stripped so it never persists as a root turn."""
    events: list[tuple[str, dict[str, Any]]] = []
    persisted: list[UntrackedTurnRecord] = []
    client = AcpClient(on_event=lambda et, d: events.append((et, dict(d))))
    client._acp_session_id = "native-sub"
    client._out_of_turn_settle_delay = 0.05
    def _record_sub(rec: UntrackedTurnRecord) -> int:
        persisted.append(rec)
        return 0

    client.set_untracked_turn_recorder(_record_sub)

    client._handle_session_update(_msg("subagent hello"))
    client._subagent_attr.handle_raw_event({
        "sessionId": "native-sub",
        "type": "assistant.message",
        "agentId": "child-1",
        "data": {"content": "subagent hello"},
    })
    await asyncio.sleep(0.12)

    assert persisted == []
    assert not any(et == "untracked_activity" for et, _ in events)
    assert not any(et == "turn_complete" for et, _ in events)
    assert events[-1] == ("session_state_changed", {"status": "idle"})


@pytest.mark.asyncio
async def test_superseded_out_of_turn_flushes_at_lower_index_than_next_explicit_turn(
    tmp_path: Path,
) -> None:
    """Flushing superseded out-of-turn work before turn reservation keeps latest result truthful."""
    db = Database(tmp_path / "superseded.db")
    try:
        sid = "sess-superseded"
        db.create_session(sid, "w", "container:w", "/workspaces/app", "local", "idle", 100.0)
        fake_session = SimpleNamespace(session_id=sid, turn_count=0)
        events: list[tuple[str, dict[str, Any]]] = []
        client = AcpClient(on_event=lambda et, d: events.append((et, dict(d))))
        client._out_of_turn_settle_delay = 5.0
        client.set_untracked_turn_recorder(
            lambda rec: persist_untracked_turn_legacy(db, fake_session, rec)
        )

        # Out-of-turn output streams before next explicit prompt is admitted.
        client._handle_session_update(_msg("stale out-of-turn answer"))
        # Legacy/v2 admission flushes BEFORE reserving the explicit prompt's index.
        client._cancel_out_of_turn()
        explicit_idx = fake_session.turn_count
        fake_session.turn_count += 1
        assert explicit_idx == 1

        # Explicit turn completes with end_turn -> result_snapshot MUST show explicit turn 1, not 0!
        now = time.time()
        db.create_turn(sid, explicit_idx, "new explicit prompt", now + 1.0)
        db.update_turn(sid, explicit_idx, response_text="fresh explicit answer", stop_reason="end_turn", completed_at=now + 2.0)
        field, _ = _latest_result(db, sid, _TextBudget(limit=8000))
        assert field.availability == "available"
        assert field.value is not None
        assert field.value["turn_index"] == 1
        assert field.value["stop_reason"] == "end_turn"
        assert field.value["text"] == "fresh explicit answer"
    finally:
        db.close()


def test_render_and_observations_handle_untracked_activity() -> None:
    """StreamRenderer and session_observations recognize untracked_activity cleanly."""
    renderer = StreamRenderer()
    rendered_act = renderer.render_event(
        "untracked_activity",
        {"status": "completed", "stop_reason": "unknown"},
    )
    rendered_tc = renderer.render_event(
        "turn_complete",
        {"stop_reason": "unknown", "untracked": True},
    )
    assert "Untracked native activity" in rendered_act
    assert "Untracked turn complete (unknown)" in rendered_tc
    assert OBSERVATION_KINDS["untracked_activity"] == "reported-lifecycle"


@pytest.mark.asyncio
async def test_tool_only_out_of_turn_run_without_raw_events_records_untracked_completion() -> None:
    """A root tool-only out-of-turn run without raw session events opens, persists, and completes."""
    events: list[tuple[str, dict[str, Any]]] = []
    persisted: list[UntrackedTurnRecord] = []

    def _rec(r: UntrackedTurnRecord) -> int:
        persisted.append(r)
        return 0

    client = AcpClient(on_event=lambda et, d: events.append((et, dict(d))))
    client._out_of_turn_settle_delay = 0.05
    client.set_untracked_turn_recorder(_rec)

    client._handle_session_update(ToolCallStart(
        session_update="tool_call",
        tool_call_id="tc-tool-only",
        title="bash",
        kind="execute",
        status="pending",
        raw_input={"command": "echo done"},
    ))
    client._handle_session_update(ToolCallProgress(
        session_update="tool_call_update",
        tool_call_id="tc-tool-only",
        status="completed",
        content=[ContentToolCallContent(type="content", content=TextContentBlock(type="text", text="done"))],
    ))
    await asyncio.sleep(0.12)

    assert len(persisted) == 1
    assert persisted[0].tool_call_count == 1
    assert any(et == "untracked_activity" and d.get("persisted") is True for et, d in events)
    assert any(et == "turn_complete" and d.get("untracked") is True for et, d in events)
    assert events[-1] == ("session_state_changed", {"status": "idle"})


@pytest.mark.asyncio
async def test_late_subagent_tool_attribution_evicts_tool_from_root_tracking() -> None:
    """When tool.execution_start attributes an open tool to a sub-agent, root tracking evicts it."""
    events: list[tuple[str, dict[str, Any]]] = []
    persisted: list[UntrackedTurnRecord] = []

    def _rec(r: UntrackedTurnRecord) -> int:
        persisted.append(r)
        return 0

    client = AcpClient(on_event=lambda et, d: events.append((et, dict(d))))
    client._acp_session_id = "native-subtool"
    client._out_of_turn_settle_delay = 5.0
    client.set_untracked_turn_recorder(_rec)

    client._handle_session_update(ToolCallStart(
        session_update="tool_call",
        tool_call_id="tc-sub-late",
        title="bash",
        kind="execute",
        status="pending",
        raw_input={"command": "echo child"},
    ))
    assert client._out_of_turn.has_active_tools is True

    # Late raw event tags tc-sub-late as a sub-agent tool.
    client._subagent_attr.handle_raw_event({
        "sessionId": "native-subtool",
        "type": "tool.execution_start",
        "agentId": "child-1",
        "data": {"toolCallId": "tc-sub-late"},
    })
    assert client._out_of_turn.has_active_tools is False

    # Terminal update arrives with subagent attribution; root session.idle settles with no root turn.
    client._handle_session_update(ToolCallProgress(
        session_update="tool_call_update",
        tool_call_id="tc-sub-late",
        status="completed",
    ))
    client._subagent_attr.handle_raw_event({
        "sessionId": "native-subtool",
        "type": "session.idle",
        "data": {},
    })
    assert client._out_of_turn_open is False
    assert persisted == []
    assert not any(et == "untracked_activity" for et, _ in events)


@pytest.mark.asyncio
async def test_completion_only_reattach_for_restored_root_tool_persists_output() -> None:
    """Restored root tool in pending_tool_starts opens the bracket on completion-only progress."""
    events: list[tuple[str, dict[str, Any]]] = []
    persisted: list[UntrackedTurnRecord] = []

    def _rec(r: UntrackedTurnRecord) -> int:
        persisted.append(r)
        return 3

    client = AcpClient(on_event=lambda et, d: events.append((et, dict(d))))
    client._out_of_turn_settle_delay = 0.05
    client.set_untracked_turn_recorder(_rec)
    client._activity.pending_tool_starts["tc-restored"] = ("bash", {"command": "pytest"})

    client._handle_session_update(ToolCallProgress(
        session_update="tool_call_update",
        tool_call_id="tc-restored",
        status="completed",
        content=[ContentToolCallContent(type="content", content=TextContentBlock(type="text", text="ok"))],
    ))
    await asyncio.sleep(0.12)

    assert len(persisted) == 1
    assert persisted[0].tool_call_count == 1
    assert persisted[0].tool_calls[0]["tool_call_id"] == "tc-restored"
    assert persisted[0].tool_calls[0]["title"] == "bash"
    assert persisted[0].tool_calls[0]["raw_input"] == {"command": "pytest"}
    assert any(et == "turn_complete" and d.get("turn_index") == 3 for et, d in events)


@pytest.mark.asyncio
async def test_sparse_progress_update_without_status_does_not_reactivate_completed_tool() -> None:
    """A sparse ToolCallProgress with status=None after completion must not reactivate the tool."""
    events: list[tuple[str, dict[str, Any]]] = []
    persisted: list[UntrackedTurnRecord] = []

    def _rec(r: UntrackedTurnRecord) -> int:
        persisted.append(r)
        return 0

    client = AcpClient(on_event=lambda et, d: events.append((et, dict(d))))
    client._acp_session_id = "native-sparse"
    client._host_mode = True
    client._connection = SimpleNamespace()  # type: ignore[assignment]
    client._host_transport_alive = True
    client._out_of_turn_settle_delay = 5.0
    client.set_untracked_turn_recorder(_rec)

    client._handle_session_update(ToolCallStart(
        session_update="tool_call",
        tool_call_id="tc-sparse",
        title="bash",
        kind="execute",
        status="pending",
        raw_input={"command": "echo ok"},
    ))
    client._handle_session_update(ToolCallProgress(
        session_update="tool_call_update",
        tool_call_id="tc-sparse",
        status="completed",
        content=[ContentToolCallContent(type="content", content=TextContentBlock(type="text", text="ok"))],
    ))
    # Sparse follow-up progress update omitting status must NOT reactivate tc-sparse!
    client._handle_session_update(ToolCallProgress(
        session_update="tool_call_update",
        tool_call_id="tc-sparse",
        status=None,
    ))
    assert client._out_of_turn.has_active_tools is False

    client._subagent_attr.handle_raw_event({
        "sessionId": "native-sparse",
        "type": "session.idle",
        "data": {},
    })
    assert client._out_of_turn_open is False
    assert len(persisted) == 1
    assert persisted[0].tool_calls[0]["status"] == "completed"
    assert persisted[0].tool_calls[0]["title"] == "bash"
    assert persisted[0].tool_calls[0]["raw_input"] == {"command": "echo ok"}


@pytest.mark.asyncio
async def test_subagent_attribution_after_truncation_preserves_retained_root_text_and_thoughts() -> None:
    """Sub-agent chunks arriving past the 1 MiB cap never strip retained root text or thoughts."""
    events: list[tuple[str, dict[str, Any]]] = []
    persisted: list[UntrackedTurnRecord] = []

    def _rec(r: UntrackedTurnRecord) -> int:
        persisted.append(r)
        return 0

    client = AcpClient(on_event=lambda et, d: events.append((et, dict(d))))
    client._acp_session_id = "native-trunc"
    client._out_of_turn_settle_delay = 0.05
    client.set_untracked_turn_recorder(_rec)

    root_msg = "R" * _MAX_UNTRACKED_TEXT_CHARS
    root_thought = "T" * _MAX_UNTRACKED_TEXT_CHARS
    client._handle_session_update(_msg(root_msg))
    client._handle_session_update(AgentThoughtChunk(
        session_update="agent_thought_chunk",
        content=TextContentBlock(type="text", text=root_thought),
    ))
    # Reset raw attribution text runs as if root message/thought boundaries completed, then subagent streams.
    client._subagent_attr.reset_text_runs()
    client._handle_session_update(_msg("subagent dropped msg"))
    client._handle_session_update(AgentThoughtChunk(
        session_update="agent_thought_chunk",
        content=TextContentBlock(type="text", text="subagent dropped thought"),
    ))
    client._subagent_attr.handle_raw_event({
        "sessionId": "native-trunc",
        "type": "assistant.message",
        "agentId": "child-1",
        "data": {"content": "subagent dropped msg"},
    })
    client._subagent_attr.handle_raw_event({
        "sessionId": "native-trunc",
        "type": "assistant.reasoning",
        "agentId": "child-1",
        "data": {"content": "subagent dropped thought"},
    })
    await asyncio.sleep(0.12)

    assert len(persisted) == 1
    assert persisted[0].response_text == root_msg
    assert persisted[0].thought_text == root_thought


@pytest.mark.asyncio
async def test_out_of_turn_stays_open_past_300_hold_extensions_while_active() -> None:
    """Long-running active root work on a live transport stays open beyond 300 timer cycles."""
    events: list[tuple[str, dict[str, Any]]] = []
    tracker = OutOfTurnTracker(settle_delay=1.0)
    tracker.note_content("message", "working", emit=lambda et, d: events.append((et, d)), on_fire=lambda _g: None)
    gen = tracker._generation

    for _ in range(350):
        tracker.on_settle_timer(
            gen,
            is_busy=lambda: True,
            is_running=lambda: True,
            emit=lambda et, d: events.append((et, d)),
            on_fire=lambda _g: None,
            persist_record=None,
        )
    assert tracker.open is True
    assert not any(et == "session_state_changed" and d.get("status") == "idle" for et, d in events)
    tracker.cancel(reason="load")


@pytest.mark.asyncio
async def test_flush_superseded_out_of_turn_works_across_v2_actor_and_legacy_session(
    tmp_path: Path,
) -> None:
    """Shared flush_superseded_out_of_turn flushes open runs for both legacy session and v2 actor."""
    db = Database(tmp_path / "flush.db")
    try:
        sid = "sess-flush"
        db.create_session(sid, "w", "container:w", "/workspaces/app", "local", "idle", 100.0)
        events: list[tuple[str, dict[str, Any]]] = []
        client = AcpClient(on_event=lambda et, d: events.append((et, dict(d))))
        client._out_of_turn_settle_delay = 5.0
        session_obj = SimpleNamespace(session_id=sid, turn_count=0, client=client)
        client.set_untracked_turn_recorder(lambda rec: persist_untracked_turn_legacy(db, session_obj, rec))

        client._handle_session_update(_msg("handoff pre-output"))
        flush_superseded_out_of_turn(session_obj)
        assert client._out_of_turn_open is False
        assert session_obj.turn_count == 1

        # v2 actor wrapper path (actor.driver.acp_client)
        actor_stub = SimpleNamespace(driver=SimpleNamespace(acp_client=client))
        client._handle_session_update(_msg("queued v2 pre-output"))
        flush_superseded_out_of_turn(actor_stub)
        assert client._out_of_turn_open is False
        assert session_obj.turn_count == 2
    finally:
        db.close()


def test_persist_untracked_turn_v2_returns_none_when_shared_db_absent_or_readonly(
    tmp_path: Path,
) -> None:
    """v2 recorder must return None (persisted=False) when shared turns DB is absent or read-only."""
    reg = SessionRegistryStore(tmp_path / "v2_ro.db")
    try:
        sid = "sess-v2-ro"
        reg.upsert(
            session_id=sid,
            venue_id="local",
            secret_hex="cd" * 32,
            cwd="/workspaces/app",
            state=SessionState.IDLE,
            metadata={"name": "v2-ro"},
        )
        rec = UntrackedTurnRecord(
            started_at=10.0,
            completed_at=20.0,
            response_text="unpersisted text",
            thought_text="",
            tool_calls=[],
            stop_reason="unknown",
            stop_reason_source="quiescence",
            message_chunks=1,
            thought_chunks=0,
            tool_call_count=0,
        )
        assert persist_untracked_turn_v2(reg, None, sid, rec) is None
        assert persist_untracked_turn_v2(reg, SimpleNamespace(read_only=True), sid, rec) is None
        # Confirm no v2 turn index was burned when persistence was refused.
        idx, _ = reg.allocate_turn_index(sid, prompt="first real turn")
        assert idx == 0
    finally:
        reg.close()


@pytest.mark.asyncio
async def test_late_chunk_in_admission_to_send_gap_is_preserved_without_shadowing_explicit_turn(
    tmp_path: Path,
) -> None:
    """Late out-of-turn output arriving after turn reservation preserves valid chronology and non-null columns."""
    db = Database(tmp_path / "gap.db")
    try:
        sid = "sess-gap"
        t0 = time.time()
        db.create_session(sid, "w", "container:w", "/workspaces/app", "local", "running", t0)
        # Explicit turn 0 is reserved (completed_at=NULL).
        db.create_turn(sid, 0, "new explicit prompt", t0)
        fake_session = SimpleNamespace(session_id=sid, turn_count=1)
        events: list[tuple[str, dict[str, Any]]] = []
        client = AcpClient(on_event=lambda et, d: events.append((et, dict(d))))
        client._out_of_turn_settle_delay = 5.0
        client.set_untracked_turn_recorder(
            lambda rec: persist_untracked_turn_legacy(db, fake_session, rec)
        )

        # Late out-of-turn chunk arrives in the admission-to-send gap before send_prompt().
        client._handle_session_update(_msg("late chunk before send_prompt"))
        # send_prompt() flushes with default persist=True; actual timestamps and non-null defaults are preserved.
        client._cancel_out_of_turn()
        saved_late = db.get_turn(sid, 1)
        assert saved_late is not None
        assert saved_late["response_text"] == "late chunk before send_prompt"
        assert saved_late["thought_text"] == ""
        assert json.loads(saved_late["tool_calls_json"]) == []
        assert saved_late["completed_at"] >= saved_late["started_at"]
        assert any(et == "untracked_activity" and d.get("persisted") is True for et, d in events)

        # Explicit turn 0 then completes AFTER the flush -> result_snapshot returns turn 0, NOT turn 1!
        explicit_done = max(time.time(), float(saved_late["completed_at"]) + 1.0)
        db.update_turn(sid, 0, response_text="explicit answer", stop_reason="end_turn", completed_at=explicit_done)
        field, _ = _latest_result(db, sid, _TextBudget(limit=8000))
        assert field.availability == "available"
        assert field.value is not None
        assert field.value["turn_index"] == 0
        assert field.value["text"] == "explicit answer"

        # Verify latest-turn lookup uses the composite completion-time index.
        plan = db.execute_read(
            "EXPLAIN QUERY PLAN "
            "SELECT turn_index, response_text, stop_reason, started_at, completed_at "
            "FROM turns WHERE session_id=? AND completed_at IS NOT NULL "
            "ORDER BY completed_at DESC, turn_index DESC LIMIT 1",
            (sid,),
        )
        assert any("idx_turns_session_completed" in str(dict(row).values()) for row in plan)
    finally:
        db.close()


@pytest.mark.asyncio
async def test_v2_replay_during_connect_after_explicit_reservation_does_not_shadow_explicit_turn(
    tmp_path: Path,
) -> None:
    """Retained root output replayed during v2 connect() preserves non-null defaults and valid chronology."""
    db = Database(tmp_path / "v2_connect_replay.db")
    reg = SessionRegistryStore(tmp_path / "v2_connect_reg.db")
    try:
        sid = "sess-v2-connect"
        t0 = time.time()
        db.create_session(sid, "w", "container:w", "/workspaces/app", "local", "running", t0)
        reg.upsert(
            session_id=sid,
            venue_id="local",
            secret_hex="ef" * 32,
            cwd="/workspaces/app",
            state=SessionState.RUNNING,
            metadata={"name": "v2-connect"},
        )
        explicit_idx, _ = reg.allocate_turn_index(sid, prompt="explicit turn")
        assert explicit_idx == 0
        db.create_turn(sid, 0, "explicit turn", t0)

        # During connect(), retained root output + session.idle replays and persists at v2 index 1.
        client = AcpClient()
        client._acp_session_id = "native-v2-connect"
        client._out_of_turn_settle_delay = 5.0
        client.set_untracked_turn_recorder(lambda rec: persist_untracked_turn_v2(reg, db, sid, rec))
        client._handle_session_update(_msg("retained old output"))
        client._subagent_attr.handle_raw_event({
            "sessionId": "native-v2-connect",
            "type": "session.idle",
            "data": {},
        })

        replayed = db.get_turn(sid, 1)
        assert replayed is not None
        assert replayed["response_text"] == "retained old output"
        assert replayed["thought_text"] == ""
        assert json.loads(replayed["tool_calls_json"]) == []
        assert replayed["completed_at"] >= replayed["started_at"]

        # Explicit turn 0 finishes AFTER connect() replay -> latest result MUST be turn 0!
        explicit_done = max(time.time(), float(replayed["completed_at"]) + 1.0)
        db.update_turn(sid, 0, response_text="fresh v2 answer", stop_reason="end_turn", completed_at=explicit_done)
        field, _ = _latest_result(db, sid, _TextBudget(limit=8000))
        assert field.availability == "available"
        assert field.value is not None
        assert field.value["turn_index"] == 0
        assert field.value["text"] == "fresh v2 answer"
    finally:
        reg.close()
        db.close()


@pytest.mark.asyncio
async def test_open_tool_only_bracket_stays_non_quiescent_between_terminal_tool_and_finalization() -> None:
    """Between terminal root tool progress and finalization, open out-of-turn bracket stays non-quiescent."""
    client = AcpClient()
    client._out_of_turn_settle_delay = 0.08
    client._handle_session_update(ToolCallStart(
        session_update="tool_call",
        tool_call_id="tc-gap",
        title="bash",
        kind="execute",
        status="pending",
        raw_input={"command": "echo step1"},
    ))
    client._handle_session_update(ToolCallProgress(
        session_update="tool_call_update",
        tool_call_id="tc-gap",
        status="completed",
        content=[ContentToolCallContent(type="content", content=TextContentBlock(type="text", text="step1"))],
    ))
    session_stub = SimpleNamespace(
        session_id="sess-gap-quiescence",
        status=SimpleNamespace(value="idle"),
        client=client,
        event_log=None,
        public_state=lambda: ("idle", True, "idle"),
    )
    # Before settle timer fires, bracket is still open (awaiting possible follow-up text) -> NOT quiescent!
    q_mid = evaluate_session_quiescence(session_stub, None)
    assert q_mid.quiescent is False
    assert "out_of_turn_continuation" in q_mid.busy_reasons

    # Once settle timer finalizes the bracket, quiescence restores cleanly.
    await asyncio.sleep(0.15)
    assert client._out_of_turn_open is False
    q_done = evaluate_session_quiescence(session_stub, None)
    assert q_done.quiescent is True


@pytest.mark.asyncio
async def test_terminal_tool_call_start_is_immediately_settled_and_does_not_block_completion() -> None:
    """A ToolCallStart already carrying terminal status ('completed'/'failed') settles cleanly on session.idle."""
    events: list[tuple[str, dict[str, Any]]] = []
    persisted: list[UntrackedTurnRecord] = []

    def _rec(r: UntrackedTurnRecord) -> int:
        persisted.append(r)
        return 0

    client = AcpClient(on_event=lambda et, d: events.append((et, dict(d))))
    client._acp_session_id = "native-term-start"
    client._out_of_turn_settle_delay = 5.0
    client.set_untracked_turn_recorder(_rec)

    client._handle_session_update(ToolCallStart(
        session_update="tool_call",
        tool_call_id="tc-done-at-start",
        title="bash",
        kind="execute",
        status="completed",
        raw_input={"command": "true"},
    ))
    assert "tc-done-at-start" not in client._activity.pending_tool_starts
    assert client._out_of_turn.has_active_tools is False
    assert any(
        et == "tool_call_update"
        and d.get("tool_call_id") == "tc-done-at-start"
        and d.get("status") == "completed"
        for et, d in events
    )

    # Also verify a terminal ToolCallStart clears an already-restored pending entry
    # and that restart activity restoration sees ZERO pending tools afterward.
    client._activity.pending_tool_starts["tc-pre-restored"] = ("bash", {"command": "ls"})
    client._handle_session_update(ToolCallStart(
        session_update="tool_call",
        tool_call_id="tc-pre-restored",
        title="bash",
        kind="execute",
        status="failed",
        raw_input={"command": "ls"},
    ))
    assert "tc-pre-restored" not in client._activity.pending_tool_starts

    relog = EventLog(session_id="sess-term-restore")
    for et, payload in events:
        relog.append(et, payload)
    restored_client = AcpClient()
    restore_client_activity_from_event_log(restored_client, relog)
    assert restored_client._activity.pending_tool_starts == {}

    client._subagent_attr.handle_raw_event({
        "sessionId": "native-term-start",
        "type": "session.idle",
        "data": {},
    })
    assert client._out_of_turn_open is False
    assert len(persisted) == 1
    assert persisted[0].tool_call_count == 2
    assert any(et == "turn_complete" and d.get("untracked") is True for et, d in events)


@pytest.mark.asyncio
async def test_core_v2_acp_driver_seeds_request_id_on_adopt_false_resync_load() -> None:
    """AcpSessionDriver seeds request IDs before initialize on adopt=False load_session resyncs too."""
    from agent_bridge.core_v2.acp_driver import AcpDriverConfig, AcpSessionDriver

    seeded_ids: list[int] = []
    loaded_sids: list[str] = []

    class _FakeClient:
        auto_approve = True

        def seed_reattach_request_id(self, value: int) -> None:
            seeded_ids.append(value)

        async def start_streams(self, *_a: Any, **_kw: Any) -> None:
            return None

        async def load_session(self, *, cwd: str, session_id: str, **_kw: Any) -> None:
            loaded_sids.append(session_id)

        async def shutdown(self) -> None:
            return None

    class _FakeHostClient:
        child_alive = True
        child_exit_code = 0

        async def inspect(self, *, timeout: float = 1.0) -> dict[str, Any]:
            return {"state": "responsive", "snapshot": {"next_client_request_id": 77}}

    class _FakeStreams:
        reader = object()
        writer = object()
        on_transport_lost: Any = None
        on_child_exit: Any = None

        async def aclose(self) -> None:
            return None

    async def _open_streams(*_a: Any, **_kw: Any) -> Any:
        return _FakeStreams()

    connected: Any = SimpleNamespace(
        registration=SimpleNamespace(session_id="s-resync"),
        attachment=SimpleNamespace(
            client=_FakeHostClient(),
            hello=SimpleNamespace(child_pid=1234, max_seq=12),
        ),
    )
    cfg = AcpDriverConfig(cwd="/workspaces/app", acp_session_id="native-existing", default_adopt=False)
    driver = AcpSessionDriver(
        connected,
        cfg,
        streams_opener=_open_streams,
        acp_client_factory=lambda **_kw: _FakeClient(),
    )
    resumed_id = await driver.connect(adopt=False)
    assert resumed_id == "native-existing"
    assert seeded_ids == [77]
    assert loaded_sids == ["native-existing"]


@pytest.mark.asyncio
async def test_core_v2_run_turn_background_excludes_pre_dispatch_connect_replay_output(
    tmp_path: Path,
) -> None:
    """_run_turn_background scopes collected output to _on_dispatch so pre-dispatch replay never leaks into turn result."""
    from agent_bridge.core_v2.facade import CoreV2SessionFacade
    from agent_bridge.core_v2.facade_prompts import _TurnHandle

    db = Database(tmp_path / "v2_bg.db")
    reg = SessionRegistryStore(tmp_path / "v2_bg_reg.db")
    try:
        sid = "sess-v2-bg"
        db.create_session(sid, "w", "container:w", "/workspaces/app", "local", "idle", time.time())
        reg.upsert(
            session_id=sid,
            venue_id="local",
            secret_hex="ab" * 32,
            cwd="/workspaces/app",
            state=SessionState.IDLE,
            metadata={"name": "w"},
        )
        legacy_stub: Any = SimpleNamespace(_db=db, db=db)
        engine_stub: Any = SimpleNamespace(get_actor=lambda _s: None)
        facade = CoreV2SessionFacade(
            legacy_manager=legacy_stub,
            engine=engine_stub,
            registry=reg,
            transport_factory=lambda _s, _m: SimpleNamespace(),
            enabled=True,
        )
        event_log = facade._event_log_for(sid)

        class _FakeActor:
            def snapshot(self) -> Any:
                return SimpleNamespace(
                    session_id=sid,
                    state=SessionState.IDLE,
                    launch_id=None,
                    last_acked=0,
                    error=None,
                )

            async def submit(
                self,
                prompt: str,
                *,
                dedup_key: str | None = None,
                cancelled_check: Any = None,
                on_dispatch: Any = None,
                dispatch_gate: Any = None,
            ) -> dict[str, Any]:
                # Simulate retained old output replaying during connect() BEFORE _on_dispatch!
                event_log.append("agent_message", {"text": "STALE_PRE_DISPATCH_TEXT"})
                event_log.append("agent_thought", {"text": "STALE_THOUGHT"})
                if callable(on_dispatch):
                    on_dispatch()
                event_log.append("agent_message", {"text": "FRESH_ANSWER"})
                event_log.append("agent_thought", {"text": "FRESH_THOUGHT"})
                event_log.append("turn_complete", {"stop_reason": "end_turn"})
                return {"stop_reason": "end_turn", "acp_session_id": "native-bg"}

        turn_idx, _ = reg.allocate_turn_index(sid, prompt="new prompt")
        handle = _TurnHandle(turn_index=turn_idx, generation=0)
        await facade._run_turn_background(
            sid,
            _FakeActor(),  # type: ignore[arg-type]
            "new prompt",
            turn_index=turn_idx,
            dedup_key=None,
            handle=handle,
        )
        row = db.get_turn(sid, turn_idx)
        assert row is not None
        assert row["response_text"] == "FRESH_ANSWER"
        assert row["thought_text"] == "FRESH_THOUGHT"
        assert "STALE_PRE_DISPATCH_TEXT" not in row["response_text"]

        # Interrupted after connect() replay but before _on_dispatch must NOT persist replayed text.
        class _PreDispatchInterruptActor(_FakeActor):
            async def submit(
                self,
                prompt: str,
                *,
                dedup_key: str | None = None,
                cancelled_check: Any = None,
                on_dispatch: Any = None,
                dispatch_gate: Any = None,
            ) -> dict[str, Any]:
                event_log.append("agent_message", {"text": "REPLAYED_BEFORE_INTERRUPT"})
                event_log.append("agent_thought", {"text": "REPLAYED_THOUGHT"})
                return {"stop_reason": "interrupted", "acp_session_id": "native-bg"}

        int_idx, _ = reg.allocate_turn_index(sid, prompt="interrupted prompt")
        int_handle = _TurnHandle(turn_index=int_idx, generation=0)
        await facade._run_turn_background(
            sid,
            _PreDispatchInterruptActor(),  # type: ignore[arg-type]
            "interrupted prompt",
            turn_index=int_idx,
            dedup_key=None,
            handle=int_handle,
        )
        int_row = db.get_turn(sid, int_idx)
        assert int_row is not None
        assert int_row["stop_reason"] == "interrupted"
        assert int_row["response_text"] == ""
        assert (int_row["thought_text"] or "") == ""
    finally:
        reg.close()
        db.close()


@pytest.mark.asyncio
async def test_keyed_native_holder_revalidated_after_out_of_turn_flush_changes_turn_count(
    tmp_path: Path,
) -> None:
    """When flushing an open bracket increments turn_count, keyed-native admission revalidates expected_turn_index."""
    from agent_bridge.native_keyed_admission import KeyedNativePrompt
    from agent_bridge.session_manager import Session, SessionManager
    from agent_bridge.session_status import SessionStatus
    from agent_bridge.transport import SpawnTarget

    db = Database(tmp_path / "keyed_flush.db")
    try:
        sid = "sess-keyed-flush"
        db.create_session(sid, "w", "local:w", "/workspaces/app", "local", "idle", time.time())
        target = SpawnTarget(type="local", cwd="/workspaces/app", worktree_id="wt-1", project="proj")
        session = Session(sid, "w", target, agent_name="local:w")
        session.acp_session_id = "native-keyed"
        session.status = SessionStatus.IDLE
        session.turn_count = 0
        session.event_log = EventLog(session_id=sid, db=db)

        client = AcpClient()
        client._host_mode = True
        client._connection = SimpleNamespace()  # type: ignore[assignment]
        client._host_transport_alive = True
        client._out_of_turn_settle_delay = 5.0
        client.set_untracked_turn_recorder(lambda rec: persist_untracked_turn_legacy(db, session, rec))
        client._handle_session_update(_msg("out-of-turn output before keyed prompt"))
        session.client = client

        mgr = SessionManager(db=db)
        mgr._sessions[sid] = session

        req = SimpleNamespace(
            expected_native_session_id="native-keyed",
            binding=SimpleNamespace(
                model_dump=lambda mode="json": {
                    "worktree_id": "wt-1",
                    "project": "proj",
                    "path": "/workspaces/app",
                    "expected_turn_index": 0,
                    "origin_kind": "resumed",
                }
            ),
        )
        # First validate_holder passes (turn_count==0), flush persists untracked turn 0 -> turn_count==1,
        # and revalidation MUST reject with native_admission_history_unproven instead of admitting turn 1!
        with pytest.raises(ValueError, match="native_admission_history_unproven"):
            await mgr._submit_prompt_locked(
                sid,
                "keyed prompt",
                native_admission=req,  # type: ignore[arg-type]
            )
        assert session.turn_count == 1
        assert db.get_turn(sid, 0) is not None
        assert db.get_turn(sid, 1) is None
        _ = KeyedNativePrompt  # keep import validated
    finally:
        db.close()
