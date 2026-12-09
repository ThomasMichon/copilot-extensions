"""Native observations never relabel unscoped managed history."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_bridge import native_result_snapshot as native
from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.models import DelegatedResultSnapshot, ResultField
from agent_bridge.native_content_origin import has_completed_origin
from agent_bridge.result_identity import ResultIdentityChangedError
from agent_bridge.result_snapshot import _latest_result
from agent_bridge.result_snapshot import build_owned_result_snapshot as legacy_snapshot
from agent_bridge.runtime_custody import RuntimeAdmission
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget
from agent_bridge.turn_custody import NativeTurnConsumer, new_handoff


def ordinary_session(
    db: Database, tmp_path: Path, client: Any,
) -> tuple[SessionManager, Session]:
    manager = SessionManager(db)
    session = Session("managed", "fixture", SpawnTarget(type="local", cwd=str(tmp_path)))
    session.status = SessionStatus.IDLE
    session.acp_session_id = client.acp_session_id
    session.client = client
    session.event_log = EventLog(db=db, session_id=session.session_id)
    db.create_session("managed", "fixture", None, str(tmp_path), "local", "idle", 1.0)
    manager._sessions[session.session_id] = session
    setattr(manager, "_notify_host_reapable", AsyncMock())
    return manager, session


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
async def test_ordinary_completed_native_result_survives_database_reopen(
    tmp_path: Path, mock_acp_client: Any, queued: bool,
) -> None:
    path = tmp_path / "ordinary.db"
    db = Database(path)
    manager, session = ordinary_session(db, tmp_path, mock_acp_client)
    if queued:
        session.status = SessionStatus.RUNNING
        receipt = await manager.submit_or_queue_prompt("managed", "fixture prompt")
        assert receipt["queued"] is True
        session.status = SessionStatus.IDLE
        await manager._drain_pending_prompts(session)
        assert not db.list_pending_prompts("managed")
    else:
        await manager.submit_prompt("managed", "fixture prompt")
    assert session._prompt_task is not None
    await session._prompt_task
    row = db.get_turn("managed", 0)
    assert row is not None and row["native_handoff_json"] is None
    assert row["response_text"] == "Hello from the agent"
    db.close()
    reopened = Database(path)
    try:
        session.event_log = EventLog(db=reopened, session_id=session.session_id)
        snapshot = native.build_owned_result_snapshot(
            db=reopened, session=session, requested_ref="managed", position=None,
            native_only=True,
        )
        assert snapshot.latest_result.availability == "available"
        assert isinstance(snapshot.latest_result.value, dict)
        assert snapshot.latest_result.value["text"] == "Hello from the agent"
        assert snapshot.incremental.availability == "not_yet_observed"
        assert snapshot.state.pending_input.availability == "unsupported_for_target"
        assert legacy_snapshot(
            db=reopened, session=session, requested_ref="managed", position=None,
        ).latest_result == snapshot.latest_result
        retained = reopened.get_turn("managed", 0)
        assert retained is not None and retained["native_accepted_at"] is None
        session.acp_session_id = "replaced-native"
        replaced = native.build_owned_result_snapshot(
            db=reopened, session=session, requested_ref="managed", position=None,
            native_only=True,
        )
        assert replaced.latest_result.availability == "unsupported_for_target"
    finally:
        reopened.close()


def test_pre_origin_database_keeps_legacy_history_unconfirmed(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    db = Database(path)
    db.create_session("managed", "fixture", None, str(tmp_path), "local", "idle", 1.0)
    db.create_turn("managed", 0, "old prompt", 1.0)
    db.update_turn("managed", 0, response_text="old answer", stop_reason="end_turn", completed_at=2.0)
    version = db.execute_read("SELECT version FROM schema_version")[0]["version"]
    db.execute_write("ALTER TABLE turns DROP COLUMN native_content_origin_json")
    db.close()
    reopened = Database(path)
    try:
        assert reopened.execute_read("SELECT version FROM schema_version")[0]["version"] == version
        row = reopened.get_turn("managed", 0)
        assert row is not None and row["native_content_origin_json"] is None
        session = Session("managed", "fixture", SpawnTarget(type="local", cwd=str(tmp_path)))
        session.acp_session_id = "native-current"
        session.status = SessionStatus.IDLE
        session.event_log = EventLog(db=reopened, session_id="managed")
        result = native.build_owned_result_snapshot(
            db=reopened, session=session, requested_ref="managed", position=None, native_only=True,
        )
        assert result.latest_result.availability == "unsupported_for_target"
        assert "old answer" not in result.model_dump_json()
        legacy = native.build_owned_result_snapshot(
            db=reopened, session=session, requested_ref="managed", position=None,
        )
        assert isinstance(legacy.latest_result.value, dict)
        assert legacy.latest_result.value["text"] == "old answer"
    finally:
        reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["row", "origin", "projection"])
async def test_native_read_refuses_identity_change_after_legacy_snapshot(
    tmp_db: Database, tmp_path: Path, mock_acp_client: Any,
    monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    manager, session = ordinary_session(tmp_db, tmp_path, mock_acp_client)
    await manager.submit_prompt("managed", "fixture prompt")
    assert session._prompt_task is not None
    await session._prompt_task
    if stage == "row":
        get_turn = tmp_db.get_turn

        def changed_row(session_id: str, index: int) -> dict[str, Any] | None:
            row = get_turn(session_id, index)
            session.acp_session_id = "native-other"
            return row

        monkeypatch.setattr(tmp_db, "get_turn", changed_row)
    elif stage == "origin":
        def changed_origin(row: dict[str, Any], native_id: str | None) -> bool:
            matches = has_completed_origin(row, native_id)
            session.acp_session_id = "native-other"
            return matches

        monkeypatch.setattr(native, "has_completed_origin", changed_origin)
    else:
        def changed_projection(*args: Any, **kwargs: Any) -> tuple[ResultField, str | None]:
            result = _latest_result(*args, **kwargs)
            session.acp_session_id = "native-other"
            return result

        monkeypatch.setattr(native, "_latest_result", changed_projection)
    with pytest.raises(ResultIdentityChangedError, match="bridge_observation_identity_changed"):
        native.build_owned_result_snapshot(
            db=tmp_db, session=session, requested_ref="managed", position=None, native_only=True,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [
    "client-before", "native-before", "client-during", "native-during",
    "client-native-during", "error", "error-result", "cancel-result", "cancelled", "transport-error",
])
async def test_ordinary_result_does_not_infer_origin_after_identity_or_prompt_failure(
    tmp_db: Database, tmp_path: Path, mock_acp_client: Any, fault: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, session = ordinary_session(tmp_db, tmp_path, mock_acp_client)
    result: dict[str, Any] = mock_acp_client.send_prompt.return_value.copy()

    async def send(_prompt: str) -> dict[str, Any]:
        if fault == "client-during":
            session.client = None
        elif fault == "native-during":
            session.acp_session_id = "native-other"
        elif fault == "client-native-during":
            mock_acp_client.acp_session_id = "native-other"
        elif fault == "error":
            result["error"] = "provider failure"
        elif fault in ("error-result", "cancel-result"):
            result["stop_reason"] = "error" if fault == "error-result" else "cancelled"
        elif fault == "cancelled":
            raise asyncio.CancelledError
        elif fault == "transport-error":
            raise ConnectionResetError("fixture transport failure")
        return result

    mock_acp_client.send_prompt = AsyncMock(side_effect=send)
    start_turn = manager._start_turn_task

    def start_after_fault(started: Any, turn: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        # The turn may run before submit_prompt's reply returns, so the fault
        # lands between the prompt's admission and the turn's first step.
        async def faulted() -> None:
            if fault == "client-before":
                session.client = None
            elif fault == "native-before":
                session.acp_session_id = "native-other"
            await turn

        return start_turn(started, faulted())

    monkeypatch.setattr(manager, "_start_turn_task", start_after_fault)
    await manager.submit_prompt("managed", "fixture prompt")
    assert session._prompt_task is not None
    if fault == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await session._prompt_task
    else:
        await session._prompt_task
    retained = tmp_db.get_turn("managed", 0)
    assert retained is not None and retained["native_content_origin_json"] is None
    session.acp_session_id = "acp-test-123"
    snapshot = native.build_owned_result_snapshot(
        db=tmp_db, session=session, requested_ref="managed", position=None, native_only=True,
    )
    assert snapshot.latest_result.availability != "available"
    assert "Hello from the agent" not in snapshot.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["response_text", "stop_reason", "completed_at", "origin"])
async def test_ordinary_result_refuses_stale_or_malformed_content_origin(
    tmp_db: Database, tmp_path: Path, mock_acp_client: Any, changed: str,
) -> None:
    manager, session = ordinary_session(tmp_db, tmp_path, mock_acp_client)
    await manager.submit_prompt("managed", "fixture prompt")
    assert session._prompt_task is not None
    await session._prompt_task
    if changed == "origin":
        tmp_db.update_turn("managed", 0, native_content_origin_json='{"version": true}')
    else:
        replacement: Any = 9.0 if changed == "completed_at" else "rewritten"
        tmp_db.update_turn("managed", 0, **{changed: replacement})
    snapshot = native.build_owned_result_snapshot(
        db=tmp_db, session=session, requested_ref="managed", position=None, native_only=True,
    )
    assert snapshot.latest_result.availability == "unsupported_for_target"
    assert "Hello from the agent" not in snapshot.model_dump_json()
    assert "rewritten" not in snapshot.model_dump_json()


@pytest.mark.parametrize("origin", [None, "native-before", "native-current"])
def test_native_result_keeps_only_content_with_matching_original_origin(
    monkeypatch: pytest.MonkeyPatch,
    origin: str | None,
) -> None:
    retained = DelegatedResultSnapshot.model_validate(
        {
            "identity": {
                "logical_delegate_kind": "session",
                "logical_delegate_id": "managed",
                "requested_ref": "managed",
                "snapshot_session_id": "managed",
                "current_session_id": "managed",
                "native_session_id": "native-current",
            },
            "fidelity": {"level": "full", "event_retention": "durable"},
            "state": {
                "session_status": "idle",
                "at_rest": True,
                "attention": {"availability": "available", "value": "turn_complete"},
                "active_work": {"availability": "available", "value": "unscoped old work"},
                "pending_input": {"availability": "available", "value": "unscoped old input"},
            },
            "latest_result": {
                "availability": "available",
                "value": {"turn_index": 3, "text": "completed answer", "stop_reason": "end_turn"},
            },
            "incremental": {
                "availability": "available",
                "items": [
                    {
                        "event_id": 1,
                        "kind": "assistant_message",
                        "summary": "unscoped old event",
                        "timestamp": 1.0,
                        "detail_ref": "unscoped-event-reference",
                    }
                ],
            },
            "limits": {"max_items": 1, "max_text_chars": 256, "used_text_chars": 100},
        }
    )
    admission = RuntimeAdmission("fixture-installation", 1, "fixture-producer")
    row: dict[str, Any] = {
        "session_id": "managed",
        "turn_index": 3,
        "runtime_custody_json": admission.document(),
        "native_handoff_json": (
            new_handoff(
                "managed",
                3,
                admission,
                NativeTurnConsumer("managed", origin, "fixture-incarnation", 1, "fixture-start"),
            )
            if origin is not None
            else None
        ),
        "native_handoff_started_at": None,
        "native_accepted_at": None,
        "native_consumed_at": None,
        "native_outcome": None,
    }
    reads: list[tuple[str, int]] = []

    def get_turn(session_id: str, index: int) -> dict[str, Any]:
        reads.append((session_id, index))
        return row

    def legacy(**_kwargs: Any) -> DelegatedResultSnapshot:
        return retained.model_copy(deep=True)

    monkeypatch.setattr(native, "legacy_snapshot", legacy)
    db: Any = SimpleNamespace(get_turn=get_turn)
    session: Any = SimpleNamespace(session_id="managed", acp_session_id="native-current")
    result = native.build_owned_result_snapshot(
        db=db,
        session=session,
        requested_ref="managed",
        position=None,
        native_only=True,
    )
    assert reads == [("managed", 3)]
    if origin == "native-current":
        assert isinstance(result.latest_result.value, dict)
        assert result.latest_result.value["text"] == "completed answer"
        assert result.limits.used_text_chars == len("completed answerend_turn")
    else:
        assert result.latest_result.availability == "unsupported_for_target"
        assert "completed answer" not in result.model_dump_json()
        assert result.limits.used_text_chars == 0
    assert "unscoped old" not in result.model_dump_json()
    assert isinstance(retained.latest_result.value, dict)
    assert retained.latest_result.value["text"] == "completed answer"
    reads.clear()
    assert (
        native.build_owned_result_snapshot(
            db=db,
            session=session,
            requested_ref="managed",
            position=None,
        )
        == retained
    )
    assert not reads
