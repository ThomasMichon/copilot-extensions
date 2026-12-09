"""Characterization of per-session call structure and interleavings.

These tests pin today's behaviour before the per-session owner serializes
operations (the session-owner design note, sections 3.2, 4 and 6). They are
characterization, not specification: when a later slice changes one of these
answers on purpose, it updates the pinned value in the same PR and says why.

- The call-site inventory lists every call one per-session method makes to
  another through ``self`` and classifies it. R3b turns same-session calls into
  inline handler calls and keeps the others as external enqueues.
- The recorded flows run the same-session calls and show whether each runs in
  the caller's task (nested) or in a task the caller spawned.
- The interleaving scenarios pause one operation at a named checkpoint and run
  another, recording which prompts reach the agent and what stays queued.
- The read-time tables pin the inputs of the status projections that the owner
  later computes from its own state.
"""

from __future__ import annotations

import ast
import asyncio
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from interleave import PER_SESSION_METHODS, CallRecorder, Interleaver

import agent_bridge
from agent_bridge.db import Database
from agent_bridge.models import AutoHandoffPolicy
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_routing import OperationStopped
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

SAME = "same-session"
OTHER = "other-session"
EXTERNAL = "external"

# (module, function, callee, first argument) -> (classification, count).
#
# SAME: the call targets the caller's own session from inside its step, so R3b
# calls the matching handler body inline. ``_kick_pending_drain`` also runs
# from the heartbeat's held-queue kick and ``_reattach_one`` from startup
# reattach; there they are external, inside a resume they are nested.
# OTHER: the call targets another session and stays an external call to that
# session's owner. EXTERNAL: a background task or a manager-level pass.
CALL_SITES: dict[tuple[str, str, str, str], tuple[str, int]] = {
    ("session_handoff", "_run_auto_handoff", "handoff_session", "session_id"): (EXTERNAL, 1),
    ("session_handoff", "_run_auto_handoff", "submit_or_queue_prompt", "successor.session_id"): (
        EXTERNAL, 1,
    ),
    ("session_handoff", "handoff_session", "end_session", "successor.session_id"): (OTHER, 1),
    ("session_handoff", "handoff_session", "resume_session", "session_id"): (SAME, 1),
    ("session_handoff", "handoff_session", "resume_session", "successor.session_id"): (OTHER, 1),
    ("session_handoff", "handoff_session", "stop_session", "session_id"): (SAME, 2),
    ("session_handoff", "handoff_session", "submit_prompt", "successor.session_id"): (OTHER, 2),
    ("session_host_reattach", "_reattach_one", "submit_prompt", "rec.session_id"): (SAME, 1),
    ("session_lifecycle", "end_session_if_idle", "end_session", "session_id"): (SAME, 1),
    ("session_monitoring", "reconcile_wedged_running", "interrupt_turn", "sid"): (EXTERNAL, 1),
    ("session_monitoring", "reconcile_wedged_running", "resync_session", "sid"): (EXTERNAL, 1),
    ("session_monitoring", "sweep_idle_sessions", "stop_session", "sid"): (EXTERNAL, 1),
    ("session_parity", "recreate_container_for_parity", "end_session", "old_session_id"): (
        OTHER, 1,
    ),
    ("session_prompts", "_kick_held_queue", "stop_session", "sid"): (EXTERNAL, 1),
    ("session_prompts", "_kick_pending_drain", "resume_session", "session.session_id"): (SAME, 1),
    ("session_prompts", "_submit_or_queue_prompt_locked", "handoff_session", "session_id"): (
        SAME, 1,
    ),
    (
        "session_prompts", "_submit_or_queue_prompt_locked", "submit_or_queue_prompt",
        "successor.session_id",
    ): (OTHER, 1),
    ("session_prompts", "_submit_prompt_locked", "resume_session", "session_id"): (SAME, 1),
    (
        "session_recovery_dormancy", "_note_disconnected_reattach_failure", "stop_session",
        "rec.session_id",
    ): (EXTERNAL, 1),
    ("session_resume", "_resync_session_admitted", "resume_session", "session_id"): (SAME, 1),
    ("session_start", "start_session", "end_session", "existing.session_id"): (OTHER, 1),
}


class _CallSiteVisitor(ast.NodeVisitor):
    """Count ``self.<per-session method>(...)`` calls in one module."""

    def __init__(self, module: str, found: Counter[tuple[str, str, str, str]]) -> None:
        self.module = module
        self.found = found
        self.functions: list[str] = []

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.functions.append(node.name)
        self.generic_visit(node)
        self.functions.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in PER_SESSION_METHODS
            and isinstance(func.value, ast.Name)
            and func.value.id == "self"
        ):
            first = ast.unparse(node.args[0]) if node.args else ""
            where = self.functions[-1] if self.functions else "<module>"
            self.found[(self.module, where, func.attr, first)] += 1
        self.generic_visit(node)


def _scan_call_sites() -> Counter[tuple[str, str, str, str]]:
    """Count per-session self-calls by module and enclosing function."""
    root = Path(agent_bridge.__file__).parent
    found: Counter[tuple[str, str, str, str]] = Counter()
    for path in sorted(root.rglob("*.py")):
        module = ".".join(path.relative_to(root).with_suffix("").parts)
        _CallSiteVisitor(module, found).visit(ast.parse(path.read_text(encoding="utf-8")))
    return found


def test_per_session_call_sites_are_inventoried() -> None:
    """Every self-call between per-session methods is classified.

    A new or moved call must be added here with its classification, so R3b
    cannot miss a same-session call that would deadlock behind its own inbox.
    """
    expected = {key: count for key, (_, count) in CALL_SITES.items()}
    assert dict(_scan_call_sites()) == expected


# --- Recorded flows -----------------------------------------------------------


def _mock_agent_proc() -> MagicMock:
    proc = MagicMock()
    proc.proc = MagicMock()
    proc.proc.pid = 12345
    proc.proc.returncode = None
    proc.proc.stderr = MagicMock()
    proc.proc.stderr.readline = AsyncMock(return_value=b"")
    return proc


class Agent:
    """A mock ACP client whose turns can be held open until cancelled."""

    def __init__(self, client: MagicMock) -> None:
        self.client = client
        self.sent: list[str] = []
        self.hold: set[str] = set()
        self.held = asyncio.Event()
        self._cancelled = asyncio.Event()
        self.launch_gate: asyncio.Event | None = None
        self.launching = asyncio.Event()
        client.send_prompt = AsyncMock(side_effect=self._send)
        client.cancel_prompt = AsyncMock(side_effect=self._cancel)

    async def _send(self, prompt: str, **_: Any) -> dict[str, Any]:
        self.sent.append(prompt)
        if any(marker in prompt for marker in self.hold):
            self.held.set()
            await self._cancelled.wait()
            self._cancelled.clear()
            return {"response_text": "", "stop_reason": "cancelled"}
        return {"response_text": "## Objective\nShip it", "stop_reason": "end_turn"}

    async def _cancel(self, **_: Any) -> None:
        self._cancelled.set()

    async def launch(self) -> None:
        """Wait at the launch gate, when one is set."""
        if self.launch_gate is not None:
            self.launching.set()
            await self.launch_gate.wait()

    def delivered(self, *markers: str) -> list[str]:
        """The markers among ``markers`` that reached the agent, in send order."""
        return [m for prompt in self.sent for m in markers if m in prompt]


@pytest.fixture
def agent(mock_acp_client: MagicMock) -> Iterator[Agent]:
    """Patch session launches to a mock client; a launch can be held at a gate.

    A fresh start launches through ``_connect_via_session_host``; a resume of a
    local session without a live Host spawns a new child and loads its session.
    """
    fake = Agent(mock_acp_client)

    async def connect(self: SessionManager, target: SpawnTarget, **kwargs: Any) -> Any:
        await fake.launch()
        return mock_acp_client, mock_acp_client.acp_session_id

    async def spawn(*args: Any, **kwargs: Any) -> MagicMock:
        await fake.launch()
        return _mock_agent_proc()

    with patch("agent_bridge.session_manager.spawn", side_effect=spawn), \
            patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client), \
            patch.object(SessionManager, "_connect_via_session_host", connect):
        yield fake


def _handoff_manager(tmp_db: Database) -> SessionManager:
    return SessionManager(tmp_db, auto_handoff=AutoHandoffPolicy(enabled=True))


async def _settle(session: Session) -> None:
    task = session._prompt_task
    if task is not None:
        await asyncio.wait_for(asyncio.shield(task), 5)


async def _stopped(manager: SessionManager, spawn_target: SpawnTarget) -> Session:
    """A STOPPED session with a native session id and no client (resumable)."""
    session = await manager.start_session(spawn_target)
    session.status = SessionStatus.STOPPED
    session.client = None
    return session


@pytest.mark.asyncio
async def test_implicit_resume_runs_nested_in_submit(
    session_manager: SessionManager, spawn_target: SpawnTarget, agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = await _stopped(session_manager, spawn_target)
    recorder = CallRecorder(session_manager, monkeypatch)

    await session_manager.submit_prompt(session.session_id, "implicit-resume")
    await _settle(session)

    assert recorder.edges(same_session=True, same_task=True) == {
        ("submit_prompt", "resume_session"),
    }
    assert recorder.edges(same_task=False) == set()
    assert agent.delivered("implicit-resume") == ["implicit-resume"]


@pytest.mark.asyncio
async def test_queued_submit_kicks_a_nested_resume(
    session_manager: SessionManager, spawn_target: SpawnTarget, agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A submit queued behind a stopped session's queue resumes it in the
    caller's task, and the resume drains the queue in order."""
    session = await _stopped(session_manager, spawn_target)
    sid = session.session_id
    session_manager._db.enqueue_prompt(sid, "queued-ahead", 0.0)
    recorder = CallRecorder(session_manager, monkeypatch)

    result = await session_manager.submit_or_queue_prompt(sid, "drain-kick")
    assert result["queued"] is True
    await _settle(session)
    await _settle(session)

    assert recorder.edges(same_session=True, same_task=True) == {
        ("submit_or_queue_prompt", "resume_session"),
    }
    assert recorder.edges(same_task=False) == set()
    assert agent.delivered("queued-ahead", "drain-kick") == ["queued-ahead", "drain-kick"]
    assert session_manager._db.count_pending_prompts(sid) == 0


@pytest.mark.asyncio
async def test_end_if_idle_ends_nested_in_its_own_step(
    session_manager: SessionManager, spawn_target: SpawnTarget, agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = await session_manager.start_session(spawn_target)
    recorder = CallRecorder(session_manager, monkeypatch)

    await session_manager.end_session_if_idle(session.session_id)

    assert recorder.edges() == {("end_session_if_idle", "end_session")}
    assert recorder.edges(same_session=True, same_task=True) == recorder.edges()


@pytest.mark.asyncio
async def test_handoff_source_resumes_and_stops_itself_nested(
    session_manager: SessionManager, spawn_target: SpawnTarget, agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source resumes itself to author the brief and stops itself at the end.

    Calls to the successor are calls to another session.
    """
    pred = await _stopped(session_manager, spawn_target)
    recorder = CallRecorder(session_manager, monkeypatch)

    succ = await session_manager.handoff_session(pred.session_id)
    await _settle(succ)

    assert recorder.edges(same_session=True, same_task=True) == {
        ("handoff_session", "resume_session"),
        ("handoff_session", "stop_session"),
    }
    assert recorder.edges(same_session=False) == {("handoff_session", "submit_prompt")}
    assert all(c.same_task for c in recorder.calls)
    assert pred.status == SessionStatus.STOPPED


@pytest.mark.asyncio
async def test_context_pressure_handoff_runs_nested_in_the_queued_submit(
    tmp_db: Database, spawn_target: SpawnTarget, agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _handoff_manager(tmp_db)
    pred = await manager.start_session(spawn_target, caller_id="wt-1")
    pred._crossed_thresholds.add("critical")
    recorder = CallRecorder(manager, monkeypatch)

    result = await manager.submit_or_queue_prompt(pred.session_id, "after-pressure")
    succ = manager.get_session(result["session_id"])
    assert succ is not None and succ is not pred
    await _settle(succ)

    assert recorder.edges(same_session=True, same_task=True) == {
        ("submit_or_queue_prompt", "handoff_session"),
        ("handoff_session", "stop_session"),
    }
    assert recorder.edges(same_session=False, same_task=True) == {
        ("submit_or_queue_prompt", "submit_or_queue_prompt"),
        ("handoff_session", "submit_prompt"),
    }
    assert recorder.edges(same_task=False) == set()


@pytest.mark.asyncio
async def test_turn_settle_hands_off_from_a_spawned_task(
    tmp_db: Database, spawn_target: SpawnTarget, agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A turn runner's settle schedules the auto-handoff as its own task.

    That task inherits the submit's frame but not its task, so after R3b it is
    an external caller of its own session's owner.
    """
    manager = _handoff_manager(tmp_db)
    session = await manager.start_session(spawn_target, caller_id="wt-1")
    session.subscriber_count = 0
    recorder = CallRecorder(manager, monkeypatch)
    agent.hold.add("long-turn")

    await manager.submit_prompt(session.session_id, "long-turn")
    await asyncio.wait_for(agent.held.wait(), 5)
    manager._handle_usage_update(
        session, {"context_size": 100, "context_used": 95, "model": "m"},
    )
    await manager.interrupt_turn(session.session_id)
    await _settle(session)
    await asyncio.gather(*list(manager._auto_handoff_tasks))

    assert ("submit_prompt", "handoff_session") in recorder.edges(
        same_session=True, same_task=False,
    )
    assert session.status == SessionStatus.STOPPED


# --- Interleaving scenarios ---------------------------------------------------


@pytest.mark.asyncio
async def test_interrupt_clears_the_queue_before_its_fence(
    session_manager: SessionManager, spawn_target: SpawnTarget, agent: Agent,
) -> None:
    """A prompt queued before the interrupt is cleared; one submitted while the
    interrupt waits at its fence waits for the interrupt's step, then runs."""
    session = await session_manager.start_session(spawn_target)
    sid = session.session_id
    agent.hold.add("turn-a")
    await session_manager.submit_or_queue_prompt(sid, "turn-a")
    await asyncio.wait_for(agent.held.wait(), 5)
    await session_manager.submit_or_queue_prompt(sid, "queued-b")
    assert session_manager._db.count_pending_prompts(sid) == 1

    interleaver = Interleaver()
    gate = interleaver.pause_at("interrupt.fenced", sid)
    with interleaver.installed():
        interrupt = asyncio.create_task(session_manager.interrupt_turn(sid))
        await gate.wait_reached()
        assert session_manager._db.count_pending_prompts(sid) == 0
        during = asyncio.create_task(session_manager.submit_or_queue_prompt(sid, "during-c"))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not during.done()  # behind the interrupt's step
        gate.release()
        await asyncio.wait_for(interrupt, 5)
        await asyncio.wait_for(during, 5)
    await _settle(session)
    await _settle(session)

    assert agent.delivered("turn-a", "queued-b", "during-c") == ["turn-a", "during-c"]
    assert session_manager._db.count_pending_prompts(sid) == 0


@pytest.mark.asyncio
async def test_stop_keeps_a_prompt_queued_at_its_fence(
    session_manager: SessionManager, spawn_target: SpawnTarget, agent: Agent,
) -> None:
    """A prompt arriving while a stop waits at its fence is queued behind the
    stop, not sent, and the stop keeps it for the next resume."""
    session = await session_manager.start_session(spawn_target)
    sid = session.session_id

    interleaver = Interleaver()
    gate = interleaver.pause_at("stop.fenced", sid)
    with interleaver.installed():
        stop = asyncio.create_task(session_manager.stop_session(sid))
        await gate.wait_reached()
        during = asyncio.create_task(session_manager.submit_or_queue_prompt(sid, "during-stop"))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not during.done()  # behind the stop's step
        gate.release()
        await asyncio.wait_for(stop, 5)
        result = await asyncio.wait_for(during, 5)
        assert result["queued"] is True

    assert session.status == SessionStatus.STOPPED
    assert agent.delivered("during-stop") == []
    assert session_manager._db.count_pending_prompts(sid) == 1


@pytest.mark.asyncio
async def test_stop_during_an_implicit_resume_waits_then_refuses_the_prompt(
    session_manager: SessionManager, spawn_target: SpawnTarget, agent: Agent,
) -> None:
    """A stop arriving while a submit's implicit resume is launching waits for
    the launch, then wins: the resumed prompt is refused and never sent.

    The launch is not preemptible, so the stop waits behind the submit's step
    and marks it to be swept. The submit's next preemptible region after the
    launch refuses it, and the stop then runs.
    """
    session = await _stopped(session_manager, spawn_target)
    sid = session.session_id
    agent.launch_gate = asyncio.Event()

    submit = asyncio.create_task(session_manager.submit_prompt(sid, "resumed-prompt"))
    await asyncio.wait_for(agent.launching.wait(), 5)
    interleaver = Interleaver()
    gate = interleaver.pause_at("stop.fenced", sid)
    with interleaver.installed():
        stop = asyncio.create_task(session_manager.stop_session(sid))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not stop.done() and not gate.reached.is_set()
        agent.launch_gate.set()
        agent.launch_gate = None

        with pytest.raises(OperationStopped):
            await asyncio.wait_for(submit, 5)
        await gate.wait_reached()
        gate.release()
        await asyncio.wait_for(stop, 5)

    assert session.status == SessionStatus.STOPPED
    assert agent.delivered("resumed-prompt") == []



@pytest.mark.asyncio
async def test_release_all_frees_an_operation_already_paused_at_its_checkpoint() -> None:
    interleaver = Interleaver()
    gate = interleaver.pause_at("stop.fenced", "s1")
    paused = asyncio.create_task(interleaver._hook("stop.fenced", {"session_id": "s1"}))
    await gate.wait_reached()

    interleaver.release_all()

    await asyncio.wait_for(paused, 5)


# --- Read-time status inputs --------------------------------------------------


def _bare_session(tmp_path: Path) -> Session:
    return Session("s-read", "read", SpawnTarget(type="local", cwd=str(tmp_path)))


def _event_tail(state: str | None, tool: object | None = None) -> Any:
    return SimpleNamespace(
        telemetry_conversation_state=state,
        active_tool_call=lambda include_nested=True: tool,
    )


@pytest.mark.asyncio
async def test_metadata_in_use_inputs(tmp_path: Path) -> None:
    """Each input alone marks the session's metadata in use."""
    session = _bare_session(tmp_path)
    assert session.metadata_in_use() is False

    def alone(name: str, value: Any) -> bool:
        before = getattr(session, name)
        setattr(session, name, value)
        try:
            return session.metadata_in_use()
        finally:
            setattr(session, name, before)

    assert alone("client", MagicMock()) is True
    assert alone("_local_launch_owner", object()) is True
    assert alone("_native_turn_transport", object()) is True
    assert alone("_handoff_in_progress", True) is True
    assert alone("subscriber_count", 1) is True
    session.subscriber_count = 1
    assert session.metadata_in_use(include_readers=False) is False
    session.subscriber_count = 0

    for lock in ("_lifecycle_lock", "_codespace_ownership_lock", "_turn_start_lock"):
        async with getattr(session, lock):
            assert session.metadata_in_use() is True, lock
    assert session.metadata_in_use() is False

    running = asyncio.get_running_loop().create_future()
    assert alone("_prompt_task", running) is True
    running.set_result(None)
    assert alone("_prompt_task", running) is False


@pytest.mark.parametrize(
    ("status", "state", "tool", "at_rest"),
    [
        (SessionStatus.IDLE, None, None, True),
        (SessionStatus.RUNNING, None, None, False),
        (SessionStatus.RUNNING, "end-turn", None, True),
        (SessionStatus.RUNNING, "cancelled", None, True),
        (SessionStatus.RUNNING, "end-turn", object(), False),
        (SessionStatus.RUNNING, "streaming", None, False),
        (SessionStatus.STOPPED, "end-turn", None, False),
        (SessionStatus.STARTING, "end-turn", None, False),
    ],
)
def test_is_at_rest_inputs(
    tmp_path: Path, status: SessionStatus, state: str | None, tool: object | None,
    at_rest: bool,
) -> None:
    session = _bare_session(tmp_path)
    session.status = status
    session.event_log = cast(Any, _event_tail(state, tool))
    assert session.is_at_rest() is at_rest


@pytest.mark.parametrize(
    ("status", "running", "output_age", "liveness"),
    [
        (SessionStatus.IDLE, True, 0.0, None),
        (SessionStatus.STOPPED, False, None, None),
        (SessionStatus.RUNNING, False, 0.0, "disconnected"),
        (SessionStatus.RUNNING, True, None, "active"),
        (SessionStatus.RUNNING, True, 1.0, "active"),
        (SessionStatus.RUNNING, True, 1000.0, "stalled"),
    ],
)
def test_liveness_state_inputs(
    tmp_path: Path, status: SessionStatus, running: bool, output_age: float | None,
    liveness: str | None,
) -> None:
    session = _bare_session(tmp_path)
    session.status = status
    session.client = cast(Any, SimpleNamespace(is_running=running))
    session.last_output_at = None if output_age is None else 10_000.0 - output_age
    assert session.liveness_state(now=10_000.0, stall_after_s=60.0) == liveness


def test_public_state_projects_at_rest_running_as_idle(tmp_path: Path) -> None:
    session = _bare_session(tmp_path)
    session.status = SessionStatus.RUNNING
    session.client = cast(Any, SimpleNamespace(is_running=False))
    session.event_log = cast(Any, _event_tail("end-turn"))
    assert session.public_state() == (SessionStatus.IDLE, True, None)
    session.event_log = cast(Any, _event_tail("streaming"))
    assert session.public_state() == (SessionStatus.RUNNING, False, "disconnected")
