"""Tests for the opt-in, context-pressure-driven in-place handoff policy.

Covers the proactive (usage-driven) trigger and the prompt-triggered (E2)
trigger layered on top of the ``handoff_session`` primitive, plus the fail-safe
default (no opt-in -> pressure changes nothing).
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent_bridge.db import Database
from agent_bridge.events import SseEvent
from agent_bridge.models import AutoHandoffPolicy
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget


def _mock_agent_proc() -> MagicMock:
    proc = MagicMock()
    proc.proc = MagicMock()
    proc.proc.pid = 12345
    proc.proc.returncode = None
    proc.proc.stdin = MagicMock()
    proc.proc.stdout = MagicMock()
    proc.proc.stderr = MagicMock()
    proc.proc.stderr.readline = AsyncMock(return_value=b"")
    return proc


@pytest.fixture
def _patch_spawn() -> Iterator[MagicMock]:
    with patch("agent_bridge.session_manager.spawn") as mock_spawn:
        mock_spawn.return_value = _mock_agent_proc()
        yield mock_spawn


@pytest.fixture
def _patch_acp(mock_acp_client: MagicMock) -> Iterator[MagicMock]:
    # Session Hosts are always on (dotfiles#1478): a local start now connects via
    # _connect_via_session_host, which can't stand up in a unit test. Stub it to
    # return the mock client + a stable acp id so the predecessor start lands IDLE.
    async def _fake_host_connect(
        self: SessionManager, target: SpawnTarget, **kwargs: Any,
    ) -> tuple[MagicMock, str]:
        return mock_acp_client, mock_acp_client.acp_session_id

    with patch("agent_bridge.session_manager.AcpClient") as mock_cls, \
            patch.object(
                SessionManager, "_connect_via_session_host", _fake_host_connect
            ):
        mock_cls.return_value = mock_acp_client
        yield mock_cls


def _events(session: Session, event_type: str) -> list[SseEvent]:
    assert session.event_log is not None
    return [e for e in session.event_log.get_events() if e.event == event_type]


def _sm(tmp_db: Database, **policy: Any) -> SessionManager:
    """A SessionManager with an explicit auto-handoff policy."""
    return SessionManager(tmp_db, auto_handoff=AutoHandoffPolicy(**policy))


def _cross_critical(sm: SessionManager, session: Session) -> None:
    """Drive a usage update that crosses the critical threshold."""
    sm._handle_usage_update(
        session, {"context_size": 100, "context_used": 95, "model": "m"}
    )


async def _drain_auto_tasks(sm: SessionManager) -> None:
    if sm._auto_handoff_tasks:
        await asyncio.gather(*list(sm._auto_handoff_tasks))


class TestOptInFailSafe:
    """Absent an explicit opt-in, context pressure changes nothing."""

    @pytest.mark.asyncio
    async def test_critical_without_optin_does_not_hand_off(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
    ) -> None:
        sm = SessionManager(tmp_db)  # policy off by default
        pred = await sm.start_session(spawn_target, caller_id="wt-1")

        _cross_critical(sm, pred)

        # The warning is still emitted, but no handoff is owed or scheduled.
        assert _events(pred, "context_critical")
        assert pred._handoff_pending is False
        assert not sm._auto_handoff_tasks

    def test_single_checkout_agent_is_ineligible(self, tmp_db: Database) -> None:
        sm = _sm(tmp_db, enabled=True)
        cmd_target = SpawnTarget(type="command", spawn_command=["x"])
        s = Session("id", "n", cmd_target, agent_name="cs", caller_id="wt")
        assert sm._auto_handoff_eligible(s) is False

    def test_local_worktree_agent_is_eligible_when_enabled(self, tmp_db: Database) -> None:
        sm = _sm(tmp_db, enabled=True)
        s = Session("id", "n", SpawnTarget(type="local", cwd="/tmp/x"),
                    caller_id="wt")
        assert sm._auto_handoff_eligible(s) is True


class TestProactiveHandoff:
    """The usage-driven trigger fires an in-place cutover when idle."""

    @pytest.mark.asyncio
    async def test_fires_with_existing_self_authored_brief_path(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock, mock_acp_client: MagicMock,
    ) -> None:
        mock_acp_client.send_prompt = AsyncMock(side_effect=[
            {
                "response_text": "## Objective\nShip it\n## Next steps\nGo",
                "stop_reason": "end_turn",
            },
            {
                "response_text": "seeded",
                "stop_reason": "end_turn",
            },
        ])
        sm = _sm(tmp_db, enabled=True)
        pred = await sm.start_session(spawn_target, caller_id="wt-brief")
        pred.subscriber_count = 0

        _cross_critical(sm, pred)
        await _drain_auto_tasks(sm)

        prompts = [call.args[0] for call in mock_acp_client.send_prompt.await_args_list]
        assert "Author a CONTINUATION BRIEF" in prompts[0]
        assert "CONTINUATION BRIEF" in prompts[1]
        assert pred.status == SessionStatus.STOPPED

    @pytest.mark.asyncio
    async def test_fires_when_idle_and_unwatched(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock, mock_acp_client: MagicMock,
    ) -> None:
        mock_acp_client.send_prompt = AsyncMock(return_value={
            "response_text": "## Objective\nShip it\n## Next steps\nGo",
            "stop_reason": "end_turn",
        })
        sm = _sm(tmp_db, enabled=True)
        pred = await sm.start_session(spawn_target, caller_id="wt-1")
        assert pred.status == SessionStatus.IDLE
        pred.subscriber_count = 0

        _cross_critical(sm, pred)  # idle => scheduled immediately
        assert sm._auto_handoff_tasks
        await _drain_auto_tasks(sm)

        # Predecessor retired (resumable), changeover announced, successor up.
        assert cast(SessionStatus, pred.status) == SessionStatus.STOPPED
        ho = _events(pred, "session_handoff")
        assert ho and ho[0].data["reason"] == "context-pressure"
        succ = sm.get_session(ho[0].data["rolled_to"])
        assert succ is not None and succ.caller_id == "wt-1"
        if succ._prompt_task is not None:
            await succ._prompt_task

    @pytest.mark.asyncio
    async def test_deferred_when_watched(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
    ) -> None:
        sm = _sm(tmp_db, enabled=True)  # unwatched_only defaults True
        pred = await sm.start_session(spawn_target, caller_id="wt-1")
        pred.subscriber_count = 1  # a human is attached

        _cross_critical(sm, pred)

        # Owed, but not fired: a watched session is not rolled out from under.
        assert pred._handoff_pending is True
        assert not sm._auto_handoff_tasks

    @pytest.mark.asyncio
    async def test_watched_fires_when_unwatched_only_disabled(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock, mock_acp_client: MagicMock,
    ) -> None:
        mock_acp_client.send_prompt = AsyncMock(return_value={
            "response_text": "## Objective\nX", "stop_reason": "end_turn",
        })
        sm = _sm(tmp_db, enabled=True, unwatched_only=False)
        pred = await sm.start_session(spawn_target, caller_id="wt-1")
        pred.subscriber_count = 3  # attached, but policy ignores that

        _cross_critical(sm, pred)
        assert sm._auto_handoff_tasks
        await _drain_auto_tasks(sm)

        assert pred.status == SessionStatus.STOPPED
        succ = sm.get_session(_events(pred, "session_handoff")[0].data["rolled_to"])
        if succ and succ._prompt_task is not None:
            await succ._prompt_task


class TestPromptTriggeredHandoff:
    """A prompt into a saturated session hands off first, then delivers it."""

    @pytest.mark.asyncio
    async def test_prompt_rolls_then_delivers_to_successor(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock, mock_acp_client: MagicMock,
    ) -> None:
        # Hold the successor's seed turn (the second prompt, after the
        # predecessor's brief) so the successor is still warm when the user's
        # prompt arrives, as it is in practice; an instant mock seed could
        # settle before admission and make the outcome depend on scheduling.
        release_seed = asyncio.Event()
        calls = 0

        async def send_prompt(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            if calls == 2:
                await release_seed.wait()
            return {"response_text": "## Objective\nX", "stop_reason": "end_turn"}

        mock_acp_client.send_prompt = AsyncMock(side_effect=send_prompt)
        sm = _sm(tmp_db, enabled=True)
        pred = await sm.start_session(spawn_target, caller_id="wt-1")
        pred._crossed_thresholds.add("critical")  # already saturated
        pred.subscriber_count = 2  # prompt path fires regardless of watchers

        result = await sm.submit_or_queue_prompt(pred.session_id, "next thing")

        # Predecessor retired; the user's prompt landed on a fresh successor.
        assert pred.status == SessionStatus.STOPPED
        succ = sm.get_session(_events(pred, "session_handoff")[0].data["rolled_to"])
        assert succ is not None and succ.session_id != pred.session_id
        # The successor is warm (seed turn running), so the user's prompt is
        # durably queued behind it rather than dropped.
        assert result["queued"] is True
        assert sm._db.count_pending_prompts(succ.session_id) == 1
        assert sm._db.count_pending_prompts(pred.session_id) == 0
        # The result names the session that took the prompt, so a caller acting
        # on "its" session afterwards (a cooperative stop) can follow it.
        assert result["session_id"] == succ.session_id
        assert calls == 2  # the user's prompt waits behind the held seed

        release_seed.set()
        assert succ._prompt_task is not None
        await succ._prompt_task

    @pytest.mark.asyncio
    async def test_prompt_without_optin_is_normal_delivery(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
    ) -> None:
        sm = SessionManager(tmp_db)  # policy off
        pred = await sm.start_session(spawn_target, caller_id="wt-1")
        pred._crossed_thresholds.add("critical")

        result = await sm.submit_or_queue_prompt(pred.session_id, "next thing")

        # No handoff: the prompt runs on the same (saturated) session.
        assert pred.status != SessionStatus.STOPPED
        assert result["queued"] is False
        assert not _events(pred, "session_handoff")


class TestNoResume:
    """A ``no_resume`` prompt (a cooperative stop's notice) never revives a
    session that a concurrent stop already stopped."""

    @pytest.mark.asyncio
    async def test_a_stopped_session_refuses_instead_of_resuming(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
    ) -> None:
        from agent_bridge.session_prompts import SessionStoppedError

        sm = SessionManager(tmp_db)
        session = await sm.start_session(spawn_target, caller_id="wt-1")
        await sm.stop_session(session.session_id)
        assert session.status == SessionStatus.STOPPED

        with pytest.raises(SessionStoppedError, match="^session_stopped"):
            await sm.submit_or_queue_prompt(session.session_id, "wind down", no_resume=True)
        assert session.status == SessionStatus.STOPPED
        assert sm._db.count_pending_prompts(session.session_id) == 0

    @pytest.mark.asyncio
    async def test_a_saturated_session_is_never_handed_off_for_a_no_resume_prompt(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
    ) -> None:
        sm = _sm(tmp_db, enabled=True)
        pred = await sm.start_session(spawn_target, caller_id="wt-1")
        pred._crossed_thresholds.add("critical")

        result = await sm.submit_or_queue_prompt(pred.session_id, "wind down", no_resume=True)

        assert not _events(pred, "session_handoff") and pred.status != SessionStatus.STOPPED
        assert result.get("session_id", pred.session_id) == pred.session_id

    @pytest.mark.asyncio
    async def test_a_stop_landing_after_admission_is_refused_at_turn_start(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
    ) -> None:
        """The stop serializes on a different lock than admission, so the turn
        start re-checks: a session stopped in between is refused, not resumed."""
        from agent_bridge.session_prompts import SessionStoppedError

        sm = SessionManager(tmp_db)
        session = await sm.start_session(spawn_target, caller_id="wt-1")
        real = sm._submit_or_queue_prompt_locked

        async def stop_then_admit(
            session: Session, prompt: str, *, caller_id: str | None = None, no_resume: bool = False,
        ) -> tuple[dict[str, Any], Session | None]:
            await sm.stop_session(session.session_id)  # lands between the check and the turn start
            return await real(session, prompt, caller_id=caller_id, no_resume=no_resume)

        sm._submit_or_queue_prompt_locked = stop_then_admit  # type: ignore[method-assign]
        with pytest.raises(SessionStoppedError):
            await sm.submit_or_queue_prompt(session.session_id, "wind down", no_resume=True)
        assert session.status == SessionStatus.STOPPED

    @pytest.mark.asyncio
    async def test_the_drain_kick_never_resumes_for_a_no_resume_prompt(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
    ) -> None:
        sm = SessionManager(tmp_db)
        session = await sm.start_session(spawn_target, caller_id="wt-1")
        await sm.stop_session(session.session_id)
        resumed: list[Any] = []

        async def resume(*a: Any, **k: Any) -> None:
            resumed.append(a)

        sm.resume_session = resume  # type: ignore[method-assign]
        await sm._kick_pending_drain(session, allow_resume=False)
        assert resumed == [] and session.status == SessionStatus.STOPPED

    @pytest.mark.asyncio
    async def test_a_dead_client_is_reported_as_not_running_and_never_respawned(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
    ) -> None:
        from agent_bridge.session_prompts import SessionNotRunningError

        sm = SessionManager(tmp_db)
        session = await sm.start_session(spawn_target, caller_id="wt-1")
        session.client = None  # crashed: still IDLE, not STOPPED
        resumed: list[Any] = []

        async def resume(*a: Any, **k: Any) -> None:
            resumed.append(a)

        sm.resume_session = resume  # type: ignore[method-assign]
        with pytest.raises(SessionNotRunningError, match="^session_not_running"):
            await sm.submit_or_queue_prompt(session.session_id, "wind down", no_resume=True)
        assert resumed == [] and session.status == SessionStatus.IDLE

    @pytest.mark.asyncio
    async def test_a_stop_notice_suppresses_a_deferred_handoff_until_the_stop(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
    ) -> None:
        """Usage can cross critical during the notice's own turn: the settle must
        not roll a successor the stop would then leave running."""
        sm = _sm(tmp_db, enabled=True)
        session = await sm.start_session(spawn_target, caller_id="wt-1")
        await sm.submit_or_queue_prompt(session.session_id, "wind down", no_resume=True)
        session._handoff_pending = True  # owed when the notice's turn settles
        session.status = SessionStatus.IDLE
        sm._schedule_auto_handoff_if_pending(session)
        assert not sm._auto_handoff_tasks and session._handoff_pending is False
        await sm.stop_session(session.session_id)
        assert session._stop_requested is False  # a later resume hands off normally again

    @pytest.mark.asyncio
    async def test_a_refused_stop_rolls_the_stop_marker_back(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
    ) -> None:
        from agent_bridge.session_manager import SessionBusyError

        sm = _sm(tmp_db, enabled=True)
        session = await sm.start_session(spawn_target, caller_id="wt-1")
        await sm.submit_or_queue_prompt(session.session_id, "wind down", no_resume=True)
        assert session._stop_requested is True
        monkeypatched = type(session).has_active_background_tasks
        try:
            type(session).has_active_background_tasks = property(  # type: ignore[method-assign,assignment]
                lambda self: True,
            )
            with pytest.raises(SessionBusyError):
                await sm.stop_session(session.session_id)
        finally:
            type(session).has_active_background_tasks = (  # type: ignore[method-assign]
                monkeypatched
            )
        assert session._stop_requested is False  # later handoffs behave normally again

    @pytest.mark.asyncio
    async def test_an_in_flight_handoff_yields_to_a_stop_requested_meanwhile(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock, mock_acp_client: MagicMock,
    ) -> None:
        """A handoff whose brief was being authored when the stop's notice
        arrived must not spawn a successor the stop would never reach."""
        mock_acp_client.send_prompt = AsyncMock(return_value={"response_text": "## Objective\nX",
                                                               "stop_reason": "end_turn"})
        sm = _sm(tmp_db, enabled=True)
        pred = await sm.start_session(spawn_target, caller_id="wt-1")

        async def author_then_stop(prompt: str) -> dict[str, str]:
            pred._stop_requested = True
            return {"response_text": "## Objective\nX", "stop_reason": "end_turn"}

        mock_acp_client.send_prompt.side_effect = author_then_stop
        before = set(sm._sessions)
        with pytest.raises(RuntimeError, match="stop was requested"):
            await sm.handoff_session(pred.session_id, reason="context-pressure")
        assert set(sm._sessions) == before and pred.status != SessionStatus.STOPPED

    @pytest.mark.asyncio
    async def test_a_prompt_queued_behind_the_notice_keeps_the_stop_marker(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
    ) -> None:
        sm = _sm(tmp_db, enabled=True)
        session = await sm.start_session(spawn_target, caller_id="wt-1")
        session.status = SessionStatus.RUNNING  # a turn is live: the notice queues
        await sm.submit_or_queue_prompt(session.session_id, "wind down", no_resume=True)
        result = await sm.submit_or_queue_prompt(session.session_id, "another ask")
        assert result["queued"] is True and session._stop_requested is True
