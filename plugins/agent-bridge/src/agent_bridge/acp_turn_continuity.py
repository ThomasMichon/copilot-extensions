"""Post-restart ACP request-ID continuity and out-of-turn native activity tracking.

Keeps reattached Session Host connections from colliding with prior frontends'
low JSON-RPC request IDs, logs unattributed stale ``stopReason`` responses
without disturbing live turns, and records out-of-turn native runs with
explicit ``untracked_activity`` / ``turn_complete`` outcomes persisted before
event publication.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast

if TYPE_CHECKING:
    from .acp_client import AcpClient

_T = TypeVar("_T")

log = logging.getLogger("agent-bridge")

# Copilot CLI runs on Node.js where JSON numbers lose integer precision above
# Number.MAX_SAFE_INTEGER (2**53 - 1). Keep all client request IDs strictly
# below this bound with headroom for long-lived connections.
MAX_SAFE_JS_INT = (1 << 53) - 1
_MAX_SEED_REQUEST_ID = MAX_SAFE_JS_INT - 10_000_000
_FALLBACK_BASE = 100_000_000
_FALLBACK_STRIDE = 1_000_000
_LAST_FALLBACK_REQUEST_ID = 0

_MAX_UNTRACKED_TEXT_CHARS = 1_048_576
_MAX_UNTRACKED_TOOL_CALLS = 256
_UNTRACKED_PROMPT_PLACEHOLDER = "[untracked native activity]"

_KNOWN_STOP_REASONS = frozenset({
    "end_turn",
    "max_tokens",
    "max_turn_requests",
    "refusal",
    "cancelled",
    "canceled",
    "interrupted",
})


@dataclass(frozen=True)
class UntrackedTurnRecord:
    """Immutable snapshot of a settled out-of-turn native run."""

    started_at: float
    completed_at: float
    response_text: str
    thought_text: str
    tool_calls: list[dict[str, Any]]
    stop_reason: str
    stop_reason_source: str
    message_chunks: int
    thought_chunks: int
    tool_call_count: int
    incomplete: bool = False


def allocate_reattach_request_id(
    host_next_id: int | None = None,
    *,
    floor: int = 0,
) -> int:
    """Choose a starting JSON-RPC request ID for a reattaching ACP connection.

    When the surviving Session Host reports its observed ``next_client_request_id``
    high-water mark, use that authoritative floor directly (deterministic and
    immune to wall-clock rollback). When reattaching to a pre-upgrade or v2 Host
    that does not report ``next_client_request_id``, fall back to a best-effort
    high-range monotonic floor strictly below JS ``Number.MAX_SAFE_INTEGER`` so
    reattached requests avoid colliding with prior frontends' low IDs (0, 1, 2).
    """
    global _LAST_FALLBACK_REQUEST_ID
    safe_floor = floor if type(floor) is int and 0 < floor <= _MAX_SEED_REQUEST_ID else 0
    if type(host_next_id) is int and 1 <= host_next_id <= _MAX_SEED_REQUEST_ID:
        return min(_MAX_SEED_REQUEST_ID, max(host_next_id, safe_floor))
    now_ms = int(time.time() * 1000)
    time_seed = now_ms * 1000 if now_ms > 0 else _FALLBACK_BASE
    candidate = max(
        _FALLBACK_BASE,
        safe_floor,
        min(_MAX_SEED_REQUEST_ID, time_seed),
        _LAST_FALLBACK_REQUEST_ID + _FALLBACK_STRIDE,
    )
    if candidate > _MAX_SEED_REQUEST_ID:
        candidate = _FALLBACK_BASE + ((candidate - _FALLBACK_BASE) % (_MAX_SEED_REQUEST_ID - _FALLBACK_BASE))
    _LAST_FALLBACK_REQUEST_ID = candidate
    return candidate


def apply_initial_request_id(connection: Any, initial_request_id: int | None) -> bool:
    """Seed ``acp.Connection._next_request_id`` before sending ``initialize``."""
    if type(initial_request_id) is not int or not 1 <= initial_request_id <= _MAX_SEED_REQUEST_ID:
        return False
    conn = getattr(connection, "_conn", None)
    current = getattr(conn, "_next_request_id", None)
    if conn is None or type(current) is not int:
        return False
    if initial_request_id > current:
        conn._next_request_id = initial_request_id
    return True


async def probe_host_next_request_id(sock: Any, *, timeout: float = 0.5) -> int | None:
    """Best-effort read of ``next_client_request_id`` from a Session Host."""
    inspect_fn = getattr(sock, "inspect", None)
    if not callable(inspect_fn):
        return None
    try:
        observed = await inspect_fn(timeout=timeout)
    except Exception:
        return None
    if not isinstance(observed, dict) or observed.get("state") != "responsive":
        return None
    snapshot = observed.get("snapshot")
    if not isinstance(snapshot, dict):
        return None
    value = snapshot.get("next_client_request_id")
    if type(value) is int and 1 <= value <= _MAX_SEED_REQUEST_ID:
        return value
    return None


def _normalize_unmatched_stop_reason(raw: object) -> str:
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned == "canceled":
            return "cancelled"
        if cleaned in _KNOWN_STOP_REASONS:
            return cleaned
        if cleaned:
            return cleaned[:64]
    return "unknown"


def install_unmatched_response_observer(
    connection: Any,
    *,
    is_loading: Callable[[], bool],
    on_stale_response: Callable[[str, Any], None],
) -> bool:
    """Observe incoming JSON-RPC ``stopReason`` responses not owned by any pending RPC.

    ``acp.Connection._receive_loop`` invokes observers synchronously before
    ``_process_message`` resolves ``_pending``, so a response whose ``id`` is
    absent from ``_pending`` is guaranteed unmatched by this connection. It is
    reported strictly as diagnostic evidence and never settles an active turn.
    """
    conn = getattr(connection, "_conn", None)
    add_observer = getattr(conn, "add_observer", None)
    pending = getattr(conn, "_pending", None)
    if conn is None or not callable(add_observer) or not isinstance(pending, dict):
        return False

    def _observer(event: Any) -> None:
        direction = getattr(event, "direction", None)
        dir_val = getattr(direction, "value", direction)
        if dir_val != "incoming":
            return
        msg = getattr(event, "message", None)
        if not isinstance(msg, dict) or "method" in msg or "id" not in msg:
            return
        result = msg.get("result")
        if not isinstance(result, dict) or "stopReason" not in result:
            return
        req_id = msg["id"]
        if req_id in pending:
            return
        if is_loading():
            return
        reason = _normalize_unmatched_stop_reason(result.get("stopReason"))
        on_stale_response(reason, req_id)

    try:
        add_observer(_observer)
    except Exception:
        return False
    return True


class OutOfTurnTracker:
    """Generation-guarded tracker for root native activity outside an explicit prompt."""

    def __init__(self, *, settle_delay: float = 2.0) -> None:
        self.open: bool = False
        self.settle_handle: asyncio.TimerHandle | None = None
        self.settle_delay: float = settle_delay
        self._generation: int = 0
        self._started_at: float | None = None
        self._response_chunks: list[str] = []
        self._response_chars: int = 0
        self._response_dropped_chunks: int = 0
        self._thought_chunks: list[str] = []
        self._thought_chars: int = 0
        self._thought_dropped_chunks: int = 0
        self._tool_calls: dict[str, dict[str, Any]] = {}
        self._active_tool_ids: set[str] = set()
        self._message_chunks: int = 0
        self._thought_chunks_count: int = 0

    @property
    def has_active_tools(self) -> bool:
        return bool(self._active_tool_ids)

    @property
    def has_output(self) -> bool:
        return (
            self._message_chunks > 0
            or self._thought_chunks_count > 0
            or bool(self._tool_calls)
        )

    def _reset_buffers(self) -> None:
        self._started_at = None
        self._response_chunks = []
        self._response_chars = 0
        self._response_dropped_chunks = 0
        self._thought_chunks = []
        self._thought_chars = 0
        self._thought_dropped_chunks = 0
        self._tool_calls = {}
        self._active_tool_ids = set()
        self._message_chunks = 0
        self._thought_chunks_count = 0

    def _open_if_needed(
        self,
        *,
        emit: Callable[[str, dict[str, Any]], None],
    ) -> asyncio.AbstractEventLoop | None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        if not self.open:
            self._reset_buffers()
            self._generation += 1
            self._started_at = time.time()
            self.open = True
            emit("session_state_changed", {"status": "running"})
        return loop

    def _arm_settle(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        on_fire: Callable[[int], None],
    ) -> None:
        if self.settle_handle is not None:
            self.settle_handle.cancel()
        gen = self._generation
        self.settle_handle = loop.call_later(
            self.settle_delay,
            on_fire,
            gen,
        )

    def note_content(
        self,
        kind: Literal["message", "thought"],
        text: str,
        *,
        emit: Callable[[str, dict[str, Any]], None],
        on_fire: Callable[[int], None],
    ) -> None:
        loop = self._open_if_needed(emit=emit)
        if loop is None:
            return
        if kind == "message":
            self._message_chunks += 1
            if self._response_chars < _MAX_UNTRACKED_TEXT_CHARS:
                remaining = _MAX_UNTRACKED_TEXT_CHARS - self._response_chars
                piece = text[:remaining]
                self._response_chunks.append(piece)
                self._response_chars += len(piece)
            else:
                self._response_dropped_chunks += 1
        else:
            self._thought_chunks_count += 1
            if self._thought_chars < _MAX_UNTRACKED_TEXT_CHARS:
                remaining = _MAX_UNTRACKED_TEXT_CHARS - self._thought_chars
                piece = text[:remaining]
                self._thought_chunks.append(piece)
                self._thought_chars += len(piece)
            else:
                self._thought_dropped_chunks += 1
        self._arm_settle(loop, on_fire=on_fire)

    def strip_subagent_chunks(
        self,
        kind: Literal["message", "thought"],
        chunk_count: int,
    ) -> None:
        """Remove trailing buffered chunks retroactively attributed to a sub-agent."""
        if not self.open or chunk_count <= 0:
            return
        if kind == "message":
            from_dropped = min(chunk_count, self._response_dropped_chunks)
            self._response_dropped_chunks -= from_dropped
            to_strip = chunk_count - from_dropped
            take = min(to_strip, len(self._response_chunks))
            if take > 0:
                removed = self._response_chunks[-take:]
                del self._response_chunks[-take:]
                self._response_chars = max(0, self._response_chars - sum(len(s) for s in removed))
            self._message_chunks = max(0, self._message_chunks - chunk_count)
        else:
            from_dropped = min(chunk_count, self._thought_dropped_chunks)
            self._thought_dropped_chunks -= from_dropped
            to_strip = chunk_count - from_dropped
            take = min(to_strip, len(self._thought_chunks))
            if take > 0:
                removed = self._thought_chunks[-take:]
                del self._thought_chunks[-take:]
                self._thought_chars = max(0, self._thought_chars - sum(len(s) for s in removed))
            self._thought_chunks_count = max(0, self._thought_chunks_count - chunk_count)

    def remove_tool(self, tool_call_id: str) -> None:
        """Evict a tool call from root tracking once attributed to a sub-agent."""
        if not tool_call_id:
            return
        self._active_tool_ids.discard(tool_call_id)
        self._tool_calls.pop(tool_call_id, None)

    def note_tool_start(
        self,
        tool_call_id: str,
        *,
        title: str,
        kind: str,
        status: str,
        raw_input: Any,
        terminal: bool = False,
        emit: Callable[[str, dict[str, Any]], None],
        on_fire: Callable[[int], None],
    ) -> None:
        loop = self._open_if_needed(emit=emit)
        if loop is None:
            return
        if tool_call_id:
            if terminal:
                self._active_tool_ids.discard(tool_call_id)
            else:
                self._active_tool_ids.add(tool_call_id)
            if tool_call_id in self._tool_calls or len(self._tool_calls) < _MAX_UNTRACKED_TOOL_CALLS:
                self._tool_calls[tool_call_id] = {
                    "tool_call_id": tool_call_id,
                    "title": title,
                    "kind": kind,
                    "status": status,
                    "raw_input": raw_input,
                    "content": [],
                }
        self._arm_settle(loop, on_fire=on_fire)

    def note_tool_progress(
        self,
        tool_call_id: str,
        *,
        status: str | None,
        terminal: bool,
        title: str | None,
        raw_input: Any,
        content: list[str] | None,
        emit: Callable[[str, dict[str, Any]], None],
        on_fire: Callable[[int], None],
    ) -> None:
        loop = self._open_if_needed(emit=emit)
        if loop is None:
            return
        if tool_call_id:
            if terminal:
                self._active_tool_ids.discard(tool_call_id)
            else:
                self._active_tool_ids.add(tool_call_id)
            existing = self._tool_calls.get(tool_call_id)
            if existing is None and len(self._tool_calls) < _MAX_UNTRACKED_TOOL_CALLS:
                existing = {
                    "tool_call_id": tool_call_id,
                    "title": title or "",
                    "kind": "other",
                    "status": str(status or "in_progress"),
                    "raw_input": raw_input,
                    "content": [],
                }
                self._tool_calls[tool_call_id] = existing
            if existing is not None:
                if status:
                    existing["status"] = status
                if title:
                    existing["title"] = title
                if raw_input is not None:
                    existing["raw_input"] = raw_input
                if terminal and content:
                    existing["content"] = list(content)
        self._arm_settle(loop, on_fire=on_fire)

    def _build_record(
        self,
        *,
        stop_reason: str,
        stop_reason_source: str,
        incomplete: bool,
    ) -> UntrackedTurnRecord:
        now = time.time()
        return UntrackedTurnRecord(
            started_at=self._started_at if self._started_at is not None else now,
            completed_at=now,
            response_text="".join(self._response_chunks),
            thought_text="".join(self._thought_chunks),
            tool_calls=list(self._tool_calls.values()),
            stop_reason=stop_reason,
            stop_reason_source=stop_reason_source,
            message_chunks=self._message_chunks,
            thought_chunks=self._thought_chunks_count,
            tool_call_count=len(self._tool_calls),
            incomplete=incomplete,
        )

    def _finalize(
        self,
        *,
        stop_reason: str,
        stop_reason_source: str,
        incomplete: bool,
        emit_idle: bool,
        emit_turn_complete: bool,
        superseded_by_turn: bool,
        emit: Callable[[str, dict[str, Any]], None],
        persist_record: Callable[[UntrackedTurnRecord], int | None] | None,
    ) -> None:
        if self.settle_handle is not None:
            self.settle_handle.cancel()
            self.settle_handle = None
        if not self.open:
            return
        had_output = self.has_output
        record = (
            self._build_record(
                stop_reason=stop_reason,
                stop_reason_source=stop_reason_source,
                incomplete=incomplete,
            )
            if had_output
            else None
        )
        self._generation += 1
        self.open = False
        self._reset_buffers()

        if record is not None:
            turn_index: int | None = None
            if persist_record is not None:
                try:
                    turn_index = persist_record(record)
                except Exception:
                    log.warning("Failed to persist untracked turn record", exc_info=True)
                    turn_index = None
            activity_payload: dict[str, Any] = {
                "status": "incomplete" if incomplete else "completed",
                "stop_reason": record.stop_reason,
                "stop_reason_source": record.stop_reason_source,
                "attributed": False,
                "persisted": turn_index is not None,
                "message_chunks": record.message_chunks,
                "thought_chunks": record.thought_chunks,
                "tool_calls": record.tool_call_count,
                "response_chars": len(record.response_text),
            }
            if turn_index is not None:
                activity_payload["turn_index"] = turn_index
            if superseded_by_turn:
                activity_payload["superseded_by_turn"] = True
            emit("untracked_activity", activity_payload)
            if emit_turn_complete:
                tc_payload: dict[str, Any] = {
                    "stop_reason": record.stop_reason,
                    "untracked": True,
                    "stop_reason_source": record.stop_reason_source,
                }
                if turn_index is not None:
                    tc_payload["turn_index"] = turn_index
                if superseded_by_turn:
                    tc_payload["superseded_by_turn"] = True
                emit("turn_complete", tc_payload)

        if emit_idle:
            emit("session_state_changed", {"status": "idle"})

    def on_settle_timer(
        self,
        generation: int,
        *,
        is_busy: Callable[[], bool],
        is_running: Callable[[], bool],
        emit: Callable[[str, dict[str, Any]], None],
        on_fire: Callable[[int], None],
        persist_record: Callable[[UntrackedTurnRecord], int | None] | None,
    ) -> None:
        self.settle_handle = None
        if generation != self._generation or not self.open:
            return
        busy = is_busy()
        if busy and is_running():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                self._arm_settle(loop, on_fire=on_fire)
                return
        self._finalize(
            stop_reason="unknown",
            stop_reason_source="quiescence",
            incomplete=busy,
            emit_idle=True,
            emit_turn_complete=not busy,
            superseded_by_turn=False,
            emit=emit,
            persist_record=persist_record,
        )

    def on_native_idle(
        self,
        *,
        is_busy: Callable[[], bool],
        emit: Callable[[str, dict[str, Any]], None],
        persist_record: Callable[[UntrackedTurnRecord], int | None] | None,
    ) -> None:
        if not self.open or is_busy():
            return
        self._finalize(
            stop_reason="unknown",
            stop_reason_source="native_idle",
            incomplete=False,
            emit_idle=True,
            emit_turn_complete=True,
            superseded_by_turn=False,
            emit=emit,
            persist_record=persist_record,
        )

    def cancel(
        self,
        *,
        reason: Literal["superseded_by_turn", "disconnect", "load"] = "superseded_by_turn",
        emit: Callable[[str, dict[str, Any]], None] | None = None,
        persist_record: Callable[[UntrackedTurnRecord], int | None] | None = None,
        persist: bool = True,
    ) -> None:
        """Close any pending out-of-turn bracket without injecting ``idle``."""
        if not self.open:
            if self.settle_handle is not None:
                self.settle_handle.cancel()
                self.settle_handle = None
            self._reset_buffers()
            return
        if emit is None or not self.has_output or reason == "load":
            if self.settle_handle is not None:
                self.settle_handle.cancel()
                self.settle_handle = None
            self._generation += 1
            self.open = False
            self._reset_buffers()
            return
        self._finalize(
            stop_reason="unknown",
            stop_reason_source=reason,
            incomplete=(reason == "disconnect"),
            emit_idle=False,
            emit_turn_complete=(reason == "superseded_by_turn"),
            superseded_by_turn=(reason == "superseded_by_turn"),
            emit=emit,
            persist_record=(persist_record if persist else None),
        )


class AcpTurnContinuityMixin:
    """Mixin wired into ``AcpClient`` for request-ID seeding and out-of-turn tracking."""

    def seed_reattach_request_id(self, initial_request_id: int) -> None:
        """Seed the starting JSON-RPC request ID for the next ``_init_connection``."""
        cast("AcpClient", self)._initial_request_id = initial_request_id

    def set_untracked_turn_recorder(
        self, recorder: Callable[[UntrackedTurnRecord], int | None] | None,
    ) -> None:
        """Register the persist-before-publish callback for settled out-of-turn runs."""
        cast("AcpClient", self)._on_untracked_turn = recorder

    def _on_stale_prompt_response(self, stop_reason: str, request_id: Any) -> None:
        cast("AcpClient", self)._emit("untracked_activity", {
            "status": "stale_response", "stop_reason": stop_reason,
            "stop_reason_source": "acp_response", "attributed": False,
            "request_id": str(request_id),
        })

    def _on_root_native_idle(self) -> None:
        client = cast("AcpClient", self)
        if not client._prompt_in_flight and not client._loading_session:
            client._out_of_turn.on_native_idle(
                is_busy=self._out_of_turn_busy,
                emit=client._emit,
                persist_record=client._on_untracked_turn,
            )

    def _on_subagent_tool_attributed(self, tool_call_id: str) -> None:
        cast("AcpClient", self)._out_of_turn.remove_tool(tool_call_id)

    def _on_subagent_text_attributed(self, event_type: str, data: dict[str, Any]) -> None:
        client = cast("AcpClient", self)
        if not client._out_of_turn.open:
            return
        raw_count = data.get("chunk_count")
        count = int(raw_count) if isinstance(raw_count, int) else 0
        if count > 0:
            kind: Literal["message", "thought"] = (
                "message" if event_type == "subagent_message" else "thought"
            )
            client._out_of_turn.strip_subagent_chunks(kind, count)

    @property
    def _out_of_turn_open(self) -> bool:
        return cast("AcpClient", self)._out_of_turn.open

    @_out_of_turn_open.setter
    def _out_of_turn_open(self, value: bool) -> None:
        cast("AcpClient", self)._out_of_turn.open = value

    @property
    def _out_of_turn_settle_handle(self) -> asyncio.TimerHandle | None:
        return cast("AcpClient", self)._out_of_turn.settle_handle

    @_out_of_turn_settle_handle.setter
    def _out_of_turn_settle_handle(self, value: asyncio.TimerHandle | None) -> None:
        cast("AcpClient", self)._out_of_turn.settle_handle = value

    @property
    def _out_of_turn_settle_delay(self) -> float:
        return cast("AcpClient", self)._out_of_turn.settle_delay

    @_out_of_turn_settle_delay.setter
    def _out_of_turn_settle_delay(self, value: float) -> None:
        cast("AcpClient", self)._out_of_turn.settle_delay = value

    def _out_of_turn_busy(self) -> bool:
        client = cast("AcpClient", self)
        if client._subagent_attr.native_turn_active or client._out_of_turn.has_active_tools:
            return True
        sub_tools = client._subagent_attr.tool_call_agents
        if any(tid not in sub_tools for tid in client._activity.pending_tool_starts):
            return True
        if client._pending_permission_future and not client._pending_permission_future.done():
            return True
        return any(not fut.done() for fut in client._pending_elicitations.values())

    def _on_out_of_turn_timer(self, generation: int) -> None:
        client = cast("AcpClient", self)
        if client._prompt_in_flight or client._loading_session:
            return
        client._out_of_turn.on_settle_timer(
            generation,
            is_busy=self._out_of_turn_busy,
            is_running=lambda: client.is_running,
            emit=client._emit,
            on_fire=self._on_out_of_turn_timer,
            persist_record=client._on_untracked_turn,
        )

    def _cancel_out_of_turn(
        self,
        *,
        reason: Literal["superseded_by_turn", "disconnect", "load"] = "superseded_by_turn",
        persist: bool = True,
    ) -> None:
        client = cast("AcpClient", self)
        client._out_of_turn.cancel(
            reason=reason,
            emit=client._emit,
            persist_record=client._on_untracked_turn,
            persist=persist,
        )


def flush_superseded_out_of_turn(owner: Any) -> None:
    """Synchronously flush any open out-of-turn bracket before reserving a new turn index."""
    if owner is None:
        return
    driver = getattr(owner, "driver", None)
    client = getattr(driver, "acp_client", None) if driver is not None else getattr(owner, "client", None)
    if client is None:
        client = owner
    cancel_ooo = getattr(client, "_cancel_out_of_turn", None)
    if callable(cancel_ooo):
        import inspect

        maybe = cancel_ooo()
        if inspect.iscoroutine(maybe):
            maybe.close()


def bind_legacy_untracked_recorder(db: Any, session: Any, client: _T) -> _T:
    """Attach the legacy untracked-turn DB recorder to ``client`` and return it."""
    set_recorder = getattr(client, "set_untracked_turn_recorder", None)
    if callable(set_recorder):
        set_recorder(lambda record: persist_untracked_turn_legacy(db, session, record))
    return client


def _effective_untracked_completed_at(db: Any, session_id: str, record: UntrackedTurnRecord) -> float:
    """Order pre-explicit untracked output strictly before any open explicit turn."""
    completed_at = record.completed_at
    try:
        rows = db.execute_read(
            "SELECT MIN(started_at) AS min_started FROM turns "
            "WHERE session_id=? AND completed_at IS NULL",
            (session_id,),
        )
        raw_min = rows[0]["min_started"] if rows else None
        if isinstance(raw_min, (int, float)) and completed_at >= float(raw_min):
            return float(raw_min) - 1e-6
    except Exception:
        pass
    return completed_at


def persist_untracked_turn_legacy(
    db: Any,
    session: Any,
    record: UntrackedTurnRecord,
) -> int | None:
    """Persist a completed untracked native run into legacy ``sessions.db.turns``."""
    if db is None or getattr(db, "read_only", False):
        return None
    session_id = getattr(session, "session_id", None)
    if not isinstance(session_id, str) or not session_id:
        return None
    try:
        rows = db.execute_read(
            "SELECT COALESCE(MAX(turn_index), -1) + 1 AS next_idx "
            "FROM turns WHERE session_id=?",
            (session_id,),
        )
        db_next = int(rows[0]["next_idx"]) if rows else 0
        mem_next = int(getattr(session, "turn_count", 0))
        turn_index = max(db_next, mem_next)
        tc_json = json.dumps(record.tool_calls) if record.tool_calls else None
        completed_at = _effective_untracked_completed_at(db, session_id, record)
        db.execute_write(
            "INSERT INTO turns "
            "(session_id, turn_index, prompt, response_text, thought_text, "
            "stop_reason, tool_calls_json, started_at, completed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                turn_index,
                _UNTRACKED_PROMPT_PLACEHOLDER,
                record.response_text,
                record.thought_text or None,
                record.stop_reason,
                tc_json,
                record.started_at,
                completed_at,
            ),
        )
        session.turn_count = turn_index + 1
        return turn_index
    except Exception:
        log.warning(
            "Failed to persist untracked turn for session %s",
            session_id,
            exc_info=True,
        )
        return None


def make_v2_untracked_recorder(
    facade: Any,
    session_id: str,
) -> Callable[[UntrackedTurnRecord], int | None]:
    """Build the ``core_v2`` persist-before-publish callback for ``session_id``."""
    def _record(turn_record: UntrackedTurnRecord) -> int | None:
        rec = facade._registry.get(session_id)
        return persist_untracked_turn_v2(
            facade._registry,
            facade._legacy_db(),
            session_id,
            turn_record,
            ensure_session_row=(
                (lambda db: facade._ensure_db_session_row(db, rec, session_id))
                if rec is not None
                else None
            ),
        )

    return _record


def persist_untracked_turn_v2(
    registry: Any,
    legacy_db: Any,
    session_id: str,
    record: UntrackedTurnRecord,
    *,
    ensure_session_row: Callable[[Any], None] | None = None,
) -> int | None:
    """Reserve a ``core_v2`` turn index and persist the settled untracked turn row."""
    if (
        registry is None
        or not session_id
        or legacy_db is None
        or getattr(legacy_db, "read_only", False)
    ):
        return None
    try:
        turn_index, _ = registry.allocate_turn_index(
            session_id,
            prompt=_UNTRACKED_PROMPT_PLACEHOLDER,
            initial_status="incomplete" if record.incomplete else "completed",
        )
    except Exception:
        log.warning(
            "Failed to allocate v2 turn index for untracked activity on %s",
            session_id,
            exc_info=True,
        )
        return None
    try:
        if ensure_session_row is not None:
            ensure_session_row(legacy_db)
        tc_json = json.dumps(record.tool_calls) if record.tool_calls else None
        completed_at = _effective_untracked_completed_at(legacy_db, session_id, record)
        legacy_db.execute_write(
            "INSERT OR IGNORE INTO turns "
            "(session_id, turn_index, prompt, response_text, thought_text, "
            "stop_reason, tool_calls_json, started_at, completed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                int(turn_index),
                _UNTRACKED_PROMPT_PLACEHOLDER,
                record.response_text,
                record.thought_text or None,
                record.stop_reason,
                tc_json,
                record.started_at,
                completed_at,
            ),
        )
        return int(turn_index)
    except Exception:
        log.warning(
            "Failed to persist v2 untracked turn %d for %s into shared turns",
            turn_index,
            session_id,
            exc_info=True,
        )
        return None
