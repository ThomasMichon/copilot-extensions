"""Exact local managed end provider, negotiated client and ``--bridge`` CLI tests."""

from __future__ import annotations

import asyncio
from email.message import Message
import io
import json
import time
from types import SimpleNamespace
import urllib.error
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge import __main__ as cli
from agent_bridge import managed_exact_end as exact
from agent_bridge import hosted_cleanup_pending, hosted_transport_prepare, local_retirement_evidence
from agent_bridge.client import BridgeClient, BridgeClientError, BridgeConnectionError
from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.protocol import HTTP_PROTOCOL_VERSION
from agent_bridge.routes import health as health_routes
from agent_bridge.session_host.host_index import HostIndex, HostRecord
from agent_bridge.session_manager import RemoteHostRecoveryPendingError, Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

pytestmark = pytest.mark.contract(
    "agent_bridge.managed_exact_end",
    "agent_bridge.client_managed_exact_end",
    "agent_bridge.bridge_end_cli",
)


@pytest.fixture(autouse=True)
def _block_worktree_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent zero-turn worktree cleanup from touching the host Worktrees registry."""
    monkeypatch.setattr(
        "agent_bridge.session_lifecycle._cleanup_worktree",
        AsyncMock(side_effect=AssertionError("exact end attempted workspace cleanup")),
    )


def _make_local_session(
    tmp_path: Path,
    tmp_db: Database,
    *,
    session_id: str = "managed-original",
    native_id: str = "native-original",
    worktree_id: str = "wt-example",
    status: SessionStatus = SessionStatus.IDLE,
    target_type: str = "local",
    with_ownership: bool = True,
) -> tuple[SessionManager, Session, Any, Path]:
    native_history_dir = tmp_path / "session-state" / native_id
    native_history_dir.mkdir(parents=True, exist_ok=True)
    history_marker = native_history_dir / "events.jsonl"
    history_marker.write_text('{"event":"user.message"}\n', encoding="utf-8")

    target = SpawnTarget(
        type=target_type, cwd=str(tmp_path), project="example", worktree_id=worktree_id,
    )
    tmp_db.create_session(
        session_id, "original", None, str(tmp_path), target_type, status.value, time.time(),
        target_json=target.to_json(),
    )
    tmp_db.update_session_acp_id(session_id, native_id)
    if with_ownership and worktree_id:
        assert tmp_db.reserve_worktree_ownership(worktree_id, session_id, now=time.time())
    manager = SessionManager(tmp_db)
    session = manager.get_session(session_id, exact=True)
    assert session is not None
    session.status = status
    tmp_db.update_session_status(session.session_id, status.value, time.time())
    session.event_log = EventLog(db=tmp_db, session_id=session.session_id)
    client = Mock()
    client.acp_session_id = native_id
    client._prompt_in_flight = False
    client._connection = None
    client._host_mode = False
    client._host_closer = None
    client._process = None
    client.has_active_background_tasks = False
    client.active_background_tasks = []
    client.shutdown = AsyncMock()
    client.cancel_prompt = AsyncMock()
    session.client = client
    return manager, session, client, history_marker


def _api(manager: SessionManager) -> FastAPI:
    app = FastAPI()
    app.state.session_manager = manager
    app.include_router(exact.router)
    app.include_router(health_routes.router)
    return app


def test_health_advertises_managed_exact_end_capability(
    tmp_path: Path, tmp_db: Database,
) -> None:
    manager, _session, _client, _marker = _make_local_session(tmp_path, tmp_db)
    with TestClient(_api(manager)) as api:
        response = api.get("/health")
    assert response.status_code == 200
    assert response.json()["capabilities"]["managed_exact_end"] == 1


def test_exact_end_refuses_unsettled_local_launch_before_quiescing(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, session, client, _marker = _make_local_session(tmp_path, tmp_db)
    pending = tmp_db.enqueue_prompt(session.session_id, "keep admitted prompt", time.time())
    assert pending is not None
    custody = SimpleNamespace(reaped=None, reap=AsyncMock())
    monkeypatch.setitem(hosted_transport_prepare._UNSETTLED, session.session_id, custody)
    with TestClient(_api(manager)) as api:
        response = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": session.acp_session_id},
        )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "native_end_custody_held"
    assert manager._sessions[session.session_id] is session
    assert tmp_db.count_pending_prompts(session.session_id) == 1
    owner = tmp_db.get_worktree_ownership("wt-example")
    assert owner is not None and owner["session_id"] == session.session_id
    client.shutdown.assert_not_awaited()
    client.cancel_prompt.assert_not_awaited()
    custody.reap.assert_not_awaited()


@pytest.mark.parametrize("index_state", ["replacement", "unreadable", "empty"])
def test_exact_end_checks_guarded_index_before_quiescing(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, index_state: str,
) -> None:
    manager, session, client, _ = _make_local_session(tmp_path, tmp_db)
    root = tmp_path / "hosts"
    HostIndex.provision_root(root)
    path = root / "index.json"
    index = HostIndex(path)
    manager._host_index = index
    replacement = HostRecord(session.session_id, 1234, 123, 124, nonce="replacement")
    index.register(replacement)
    if index_state == "unreadable":
        path.write_text("invalid index", encoding="utf-8")
    elif index_state == "empty":
        assert index.remove(session.session_id)
    monkeypatch.setattr(local_retirement_evidence, "_empty_slot_guards", {})
    local_retirement_evidence.keep_empty_slot_guard(session.session_id)
    pending = tmp_db.enqueue_prompt(session.session_id, "preserve accepted prompt", time.time())
    assert pending is not None
    quiesce = AsyncMock(side_effect=AssertionError("guarded exact end may not quiesce"))
    if index_state != "empty":
        monkeypatch.setattr(manager, "_quiesce_session", quiesce)

    with TestClient(_api(manager)) as api:
        response = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": session.acp_session_id},
        )
    if index_state == "empty":
        assert response.status_code == 200
        assert local_retirement_evidence.empty_slot_guard(session.session_id) is None
        assert tmp_db.get_session(session.session_id) is None
        return
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "native_end_custody_held"
    quiesce.assert_not_awaited()
    client.shutdown.assert_not_awaited()
    assert tmp_db.count_pending_prompts(session.session_id) == 1
    assert manager._sessions[session.session_id] is session
    assert local_retirement_evidence.empty_slot_guard(session.session_id) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True])
async def test_end_checks_restart_durable_receipt_before_empty_index_teardown(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, managed: bool,
) -> None:
    from agent_bridge.runtime_custody import RuntimeCustodyError

    manager, session, client, _ = _make_local_session(tmp_path, tmp_db)
    sid = session.session_id
    root = tmp_path / "hosts"
    HostIndex.provision_root(root)
    manager._host_index = HostIndex(root / "index.json")
    monkeypatch.setattr(hosted_cleanup_pending, "_directory", lambda: tmp_path / "ledger")
    monkeypatch.setattr(hosted_transport_prepare, "_UNSETTLED", {})
    monkeypatch.setattr(local_retirement_evidence, "_empty_slot_guards", {})
    gone = False
    monkeypatch.setattr(hosted_cleanup_pending, "exited", lambda *_: gone)
    monkeypatch.setattr(hosted_cleanup_pending, "group_gone", lambda *_: gone)
    assert await asyncio.to_thread(
        hosted_cleanup_pending.record_incomplete_index, sid, "retained-launch",
        (123, None), (124, None), (123, None),
    )
    pending = tmp_db.enqueue_prompt(sid, "preserve accepted prompt", time.time())
    assert pending is not None
    assert session.acp_session_id is not None

    async def end() -> None:
        if managed:
            assert session.acp_session_id is not None
            await exact.end_exact(manager, sid, session.acp_session_id, if_idle=False)
        else:
            await manager.end_session(sid)

    with pytest.raises(RuntimeCustodyError if managed else RemoteHostRecoveryPendingError):
        await end()
    assert manager._sessions[sid] is session
    assert tmp_db.count_pending_prompts(sid) == 1
    owner = tmp_db.get_worktree_ownership("wt-example")
    assert owner is not None and owner["session_id"] == sid
    client.shutdown.assert_not_awaited()

    gone = True
    await end()
    assert tmp_db.get_session(sid) is None
    assert tmp_db.get_worktree_ownership("wt-example") is None


def test_exact_end_releases_assignment_preserves_history_and_unrelated_owners(
    tmp_path: Path, tmp_db: Database,
) -> None:
    manager, session, client, history_marker = _make_local_session(tmp_path, tmp_db)
    # Seed a second unrelated managed session + worktree ownership + queued prompt.
    other_target = SpawnTarget(
        type="local", cwd=str(tmp_path / "other"), project="example", worktree_id="wt-other",
    )
    tmp_db.create_session(
        "managed-other", "other", None, str(tmp_path / "other"), "local", "idle", time.time(),
        target_json=other_target.to_json(),
    )
    tmp_db.update_session_acp_id("managed-other", "native-other")
    assert tmp_db.reserve_worktree_ownership("wt-other", "managed-other", now=time.time())
    other_queue_id = tmp_db.enqueue_prompt("managed-other", "keep me intact", time.time())
    other = Session(
        session_id="managed-other",
        name="other",
        agent_name=None,
        target=other_target,
    )
    other.status = SessionStatus.IDLE
    other.acp_session_id = "native-other"
    manager._sessions["managed-other"] = other

    with TestClient(_api(manager)) as api:
        response = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": "native-original"},
        )
    assert response.status_code == 200
    assert response.json() == {
        "session_id": "managed-original",
        "native_session_id": "native-original",
        "status": "ended",
        "assignment_released": True,
        "history_preserved": True,
    }
    assert manager.get_session("managed-original", exact=True) is None
    assert tmp_db.get_session("managed-original") is None
    assert tmp_db.get_worktree_ownership("wt-example") is None
    assert history_marker.read_text(encoding="utf-8") == '{"event":"user.message"}\n'
    client.shutdown.assert_awaited_once()
    # Unrelated owner and its queued message ID remain untouched.
    assert manager.get_session("managed-other", exact=True) is not None
    assert tmp_db.get_session("managed-other") is not None
    other_owner = tmp_db.get_worktree_ownership("wt-other")
    assert other_owner is not None and other_owner["session_id"] == "managed-other"
    pending = tmp_db.list_pending_prompts("managed-other")
    assert [row["id"] for row in pending] == [other_queue_id]


def test_exact_end_refuses_alias_mismatch_missing_remote_and_extra_fields(
    tmp_path: Path, tmp_db: Database,
) -> None:
    manager, session, client, _marker = _make_local_session(tmp_path, tmp_db)
    with TestClient(_api(manager)) as api:
        # Native ID used as path instead of exact managed ID -> 404 (never alias-resolved).
        alias_resp = api.post(
            "/api/v1/sessions/native-original/end/exact",
            json={"native_session_id": "native-original"},
        )
        assert alias_resp.status_code == 404
        assert alias_resp.json()["detail"] == {"code": "native_end_unavailable"}

        # Wrong native_session_id -> 409 expected_native_mismatch.
        mismatch_resp = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": "native-different"},
        )
        assert mismatch_resp.status_code == 409
        assert mismatch_resp.json()["detail"] == {"code": "expected_native_mismatch"}

        # Extra body field rejected by strict schema.
        extra_resp = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": "native-original", "force": True},
        )
        assert extra_resp.status_code == 422

        # Non-local target refused before teardown.
        session.target = SpawnTarget(
            type="ssh", cwd="/remote", project="example", worktree_id="wt-example", host="box",
        )
        remote_resp = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": "native-original"},
        )
        assert remote_resp.status_code == 409
        assert remote_resp.json()["detail"] == {"code": "native_end_owner_unsupported"}

    assert manager.get_session("managed-original", exact=True) is session
    assert tmp_db.get_worktree_ownership("wt-example") is not None
    client.shutdown.assert_not_awaited()


def test_exact_end_refuses_retained_custody_before_teardown(
    tmp_path: Path, tmp_db: Database,
) -> None:
    from agent_bridge.runtime_custody import RuntimeInstallation, RuntimeProducer

    manager, session, client, _marker = _make_local_session(tmp_path, tmp_db)
    owner = RuntimeInstallation(
        "installation-a", "source-a", str(tmp_db.db_path.parent), str(tmp_db.db_path.absolute()),
    )
    epoch = tmp_db.initialize_runtime_epoch(owner)
    admission = tmp_db.enroll_runtime_producer(
        owner, epoch.epoch, RuntimeProducer("frontend-a", 101, "native-birth-a"),
    )
    tmp_db.execute_write(
        "INSERT INTO turns(session_id,turn_index,prompt,runtime_custody_json) "
        "VALUES (?,?,?,?)",
        (session.session_id, 0, "retained", admission.document()),
    )
    with TestClient(_api(manager)) as api:
        custody_resp = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": "native-original"},
        )
    assert custody_resp.status_code == 409
    assert custody_resp.json()["detail"]["code"] == "native_end_custody_held"
    client.shutdown.assert_not_awaited()
    assert manager.get_session("managed-original", exact=True) is session


def test_exact_end_refuses_busy_not_idle_and_pending_prompts_before_teardown(
    tmp_path: Path, tmp_db: Database,
) -> None:
    manager, session, client, _marker = _make_local_session(tmp_path, tmp_db)
    with TestClient(_api(manager)) as api:
        # Active background sub-agent blocks exact end.
        client.has_active_background_tasks = True
        client.active_background_tasks = ["bg-1"]
        busy_resp = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": "native-original"},
        )
        assert busy_resp.status_code == 409
        assert busy_resp.json()["detail"]["code"] == "native_end_busy"
        client.has_active_background_tasks = False
        client.active_background_tasks = []

        # if_idle refuses running turn.
        session.status = SessionStatus.RUNNING
        running_resp = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": "native-original", "if_idle": True},
        )
        assert running_resp.status_code == 409
        assert running_resp.json()["detail"] == {"code": "native_end_not_idle"}
        session.status = SessionStatus.IDLE

        # if_idle refuses queued prompts.
        tmp_db.enqueue_prompt(session.session_id, "queued prompt", time.time())
        queued_resp = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": "native-original", "if_idle": True},
        )
        assert queued_resp.status_code == 409
        assert queued_resp.json()["detail"] == {"code": "native_end_pending_prompts"}

    client.shutdown.assert_not_awaited()
    assert manager.get_session("managed-original", exact=True) is session


def test_exact_end_reports_lifecycle_busy_when_lock_contended(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, session, _client, _marker = _make_local_session(tmp_path, tmp_db)
    monkeypatch.setattr(exact, "_END_TIMEOUT_SECONDS", 0.01)

    async def exercise() -> None:
        async with session._turn_start_lock:
            with pytest.raises(ValueError, match="native_end_lifecycle_busy"):
                await exact.end_exact(manager, session.session_id, "native-original")

    asyncio.run(exercise())
    assert manager.get_session("managed-original", exact=True) is session


def test_exact_end_if_idle_rejects_unattached_recovered_host_and_adopted_live_host(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Recovered unattached Host (session marked STOPPED after restart, Host still running).
    manager, session, _client, _marker = _make_local_session(
        tmp_path, tmp_db, status=SessionStatus.STOPPED,
    )
    session.client = None
    monkeypatch.setattr(
        "agent_bridge.pending_stop.unattached_launch",
        lambda _mgr, _sess: object(),
    )
    with TestClient(_api(manager)) as api:
        unattached_resp = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": "native-original", "if_idle": True},
        )
    assert unattached_resp.status_code == 409
    assert unattached_resp.json()["detail"] == {"code": "native_end_not_idle"}
    assert manager.get_session("managed-original", exact=True) is session
    assert tmp_db.get_worktree_ownership("wt-example") is not None

    # 2. Reattached adopted Host (session marked IDLE after restart, Host turn live/unknown).
    monkeypatch.setattr("agent_bridge.pending_stop.unattached_launch", lambda _m, _s: None)
    session.status = SessionStatus.IDLE
    tmp_db.update_session_status(session.session_id, "idle", time.time())
    monkeypatch.setattr(manager, "_hosted_turn_live", AsyncMock(return_value=True))
    with TestClient(_api(manager)) as api:
        adopted_resp = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": "native-original", "if_idle": True},
        )
    assert adopted_resp.status_code == 409
    assert adopted_resp.json()["detail"] == {"code": "native_end_not_idle"}
    assert manager.get_session("managed-original", exact=True) is session
    assert tmp_db.get_worktree_ownership("wt-example") is not None


def test_exact_end_bounds_stalled_teardown_releases_locks_and_retains_ownership(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, session, client, _marker = _make_local_session(tmp_path, tmp_db)
    monkeypatch.setattr(exact, "_END_TIMEOUT_SECONDS", 0.05)

    async def stalled_close() -> None:
        await asyncio.sleep(5.0)

    conn = Mock()
    conn.close = AsyncMock(side_effect=stalled_close)
    client._connection = conn

    async def exercise() -> None:
        with pytest.raises(RuntimeError, match="native_end_unconfirmed"):
            await exact.end_exact(manager, session.session_id, "native-original")
        # Locks are released promptly after timeout so later lifecycle calls are not blocked.
        assert not session._turn_start_lock.locked()
        assert not session._lifecycle_lock.locked()

    asyncio.run(exercise())
    assert manager.get_session("managed-original", exact=True) is session
    assert session.client is client
    assert tmp_db.get_session("managed-original") is not None
    owner = tmp_db.get_worktree_ownership("wt-example")
    assert owner is not None and owner["session_id"] == "managed-original"


@pytest.mark.parametrize("stage", ["host_probe", "teardown"])
def test_durable_message_admission_is_fenced_during_exact_end_probe_and_teardown(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    import httpx
    from agent_bridge.routes import prompts as prompts_routes

    manager, session, client, _marker = _make_local_session(tmp_path, tmp_db)
    app = _api(manager)
    app.include_router(prompts_routes.router, prefix="/api/v1/sessions")
    paused, release = asyncio.Event(), asyncio.Event()

    if stage == "host_probe":
        async def suspended_probe(_sess: Any) -> bool:
            paused.set()
            await release.wait()
            return False

        monkeypatch.setattr(manager, "_hosted_turn_live", suspended_probe)
    else:
        async def suspended_shutdown() -> None:
            paused.set()
            await release.wait()

        client.shutdown = AsyncMock(side_effect=suspended_shutdown)

    async def exercise() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture",
        ) as api:
            ending = asyncio.create_task(
                exact.end_exact(
                    manager, session.session_id, "native-original", if_idle=True,
                ),
            )
            try:
                await asyncio.wait_for(paused.wait(), 2.0)
                raced = await api.post(
                    f"/api/v1/sessions/{session.session_id}/messages",
                    json={
                        "prompt": "late durable input",
                        "idempotency_key": f"race-{stage}",
                    },
                )
                assert raced.status_code == 409
                assert raced.json()["detail"] == {"code": "session_teardown_active"}
                assert tmp_db.list_pending_prompts(session.session_id) == []
            finally:
                release.set()
            result = await asyncio.wait_for(ending, 2.0)
            assert result.status == "ended"
            assert tmp_db.execute_read(
                "SELECT 1 FROM managed_message_receipts WHERE idempotency_key=?",
                (f"race-{stage}",),
            ) == []

    asyncio.run(exercise())


def test_durable_message_admission_still_queues_during_ordinary_stop_or_interrupt(
    tmp_path: Path, tmp_db: Database,
) -> None:
    from agent_bridge.routes import prompts as prompts_routes
    from agent_bridge.turn_admission import teardown_fence

    manager, session, _client, _marker = _make_local_session(tmp_path, tmp_db)
    app = _api(manager)
    app.include_router(prompts_routes.router, prefix="/api/v1/sessions")

    with teardown_fence(session, defer_send=True), TestClient(app) as api:
        accepted = api.post(
            f"/api/v1/sessions/{session.session_id}/messages",
            json={
                "prompt": "queued during ordinary stop or interrupt",
                "idempotency_key": "ordinary-teardown-queue",
            },
        )
    assert accepted.status_code == 202
    assert accepted.json()["queued"] is True
    assert len(tmp_db.list_pending_prompts(session.session_id)) == 1


def test_exact_end_reports_unconfirmed_when_postcondition_fails(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, session, _client, _marker = _make_local_session(tmp_path, tmp_db)
    monkeypatch.setattr(manager, "_end_session_owned", AsyncMock(return_value=None))
    with TestClient(_api(manager)) as api:
        response = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": "native-original"},
        )
    assert response.status_code == 502
    assert response.json()["detail"] == {"code": "native_end_unconfirmed"}


def test_exact_end_retains_session_and_ownership_when_db_delete_fails_and_retry_succeeds(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    manager, session, _client, _marker = _make_local_session(tmp_path, tmp_db)
    real_delete = tmp_db.delete_session
    fail_once = [True]

    def flaky_delete(session_id: str, *, release_ownership: bool = False) -> None:
        if fail_once[0]:
            fail_once[0] = False
            raise sqlite3.OperationalError("database is locked")
        real_delete(session_id, release_ownership=release_ownership)

    monkeypatch.setattr(tmp_db, "delete_session", flaky_delete)
    with TestClient(_api(manager)) as api:
        first = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": "native-original"},
        )
        assert first.status_code == 502
        assert first.json()["detail"] == {"code": "native_end_unconfirmed"}
        # Session, DB row, and worktree ownership remain intact after DB delete failure.
        assert manager.get_session("managed-original", exact=True) is session
        assert session.status != SessionStatus.ENDED
        assert tmp_db.get_session("managed-original") is not None
        owner = tmp_db.get_worktree_ownership("wt-example")
        assert owner is not None and owner["session_id"] == "managed-original"

        # Retrying once the DB clears completes cleanup cleanly instead of returning 404.
        second = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": "native-original"},
        )
    assert second.status_code == 200
    assert second.json() == {
        "session_id": "managed-original",
        "native_session_id": "native-original",
        "status": "ended",
        "assignment_released": True,
        "history_preserved": True,
    }
    assert manager.get_session("managed-original", exact=True) is None
    assert tmp_db.get_session("managed-original") is None
    assert tmp_db.get_worktree_ownership("wt-example") is None


def test_exact_end_retains_assignment_when_client_shutdown_fails(
    tmp_path: Path, tmp_db: Database,
) -> None:
    manager, session, client, _marker = _make_local_session(tmp_path, tmp_db)
    client.shutdown = AsyncMock(side_effect=OSError("shutdown failed"))
    with TestClient(_api(manager)) as api:
        response = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": "native-original"},
        )
    assert response.status_code == 502
    assert response.json()["detail"] == {"code": "native_end_unconfirmed"}
    assert manager.get_session("managed-original", exact=True) is session
    assert session.client is client
    assert tmp_db.get_session("managed-original") is not None
    owner = tmp_db.get_worktree_ownership("wt-example")
    assert owner is not None and owner["session_id"] == "managed-original"


def test_exact_end_retains_assignment_when_local_process_survives_termination(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, session, client, _marker = _make_local_session(tmp_path, tmp_db)
    proc = Mock()
    proc.returncode = None
    client._host_mode = False
    client._process = proc
    terminate = AsyncMock(return_value=None)  # leaves proc.returncode as None
    monkeypatch.setattr("agent_bridge.acp_client._terminate_process_tree", terminate)
    with TestClient(_api(manager)) as api:
        response = api.post(
            f"/api/v1/sessions/{session.session_id}/end/exact",
            json={"native_session_id": "native-original"},
        )
    assert response.status_code == 502
    assert response.json()["detail"] == {"code": "native_end_unconfirmed"}
    terminate.assert_awaited_once_with(proc)
    assert manager.get_session("managed-original", exact=True) is session
    assert session.client is client
    assert client._process is proc
    assert tmp_db.get_session("managed-original") is not None
    owner = tmp_db.get_worktree_ownership("wt-example")
    assert owner is not None and owner["session_id"] == "managed-original"


def test_client_end_managed_exact_refuses_when_capability_absent() -> None:
    client = BridgeClient("http://fixture", token="fixture")
    calls: list[tuple[str, str]] = []

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        calls.append((method, path))
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {},
            }
        raise AssertionError(f"unexpected mutation call without capability: {method} {path}")

    client._request = request  # type: ignore[method-assign]
    with pytest.raises(BridgeClientError) as refused:
        client.end_managed_exact("managed-original", "native-original")
    assert refused.value.status == 426
    assert calls == [("GET", "/health")]


def test_client_end_managed_exact_normalizes_unstructured_http_500_and_preserves_refusals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = BridgeClient("http://fixture", token="fixture")

    class _JsonResponse:
        status = 200

        def __init__(self, payload: dict[str, Any]) -> None:
            self._raw = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> _JsonResponse:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    health_payload = {
        "protocol_version": HTTP_PROTOCOL_VERSION,
        "min_protocol_version": 1,
        "capabilities": {"managed_exact_end": 1},
    }

    # Unstructured plain-text HTTP 500 through real BridgeClient._request -> native_end_unconfirmed.
    def urlopen_plain_500(req: Any, timeout: Any = None) -> Any:
        if req.full_url.endswith("/health"):
            return _JsonResponse(health_payload)
        raise urllib.error.HTTPError(
            req.full_url, 500, "Internal Server Error", Message(), io.BytesIO(b"upstream crash"),
        )

    monkeypatch.setattr("urllib.request.urlopen", urlopen_plain_500)
    with pytest.raises(BridgeClientError) as unconfirmed:
        client.end_managed_exact("managed-original", "native-original")
    assert unconfirmed.value.status == 502
    assert isinstance(unconfirmed.value.detail, dict)
    assert unconfirmed.value.detail["code"] == "native_end_unconfirmed"

    # Structured 409 refusal preserved untouched.
    def urlopen_409(req: Any, timeout: Any = None) -> Any:
        if req.full_url.endswith("/health"):
            return _JsonResponse(health_payload)
        body = json.dumps({"detail": {"code": "native_end_busy", "message": "bg task"}}).encode()
        raise urllib.error.HTTPError(req.full_url, 409, "Conflict", Message(), io.BytesIO(body))

    monkeypatch.setattr("urllib.request.urlopen", urlopen_409)
    with pytest.raises(BridgeClientError) as busy:
        client.end_managed_exact("managed-original", "native-original")
    assert busy.value.status == 409
    assert busy.value.detail == {"code": "native_end_busy", "message": "bg task"}


def test_client_end_managed_exact_returns_unconfirmed_on_connection_drop() -> None:
    client = BridgeClient("http://fixture", token="fixture")
    calls: list[tuple[str, str]] = []

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        calls.append((method, path))
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"managed_exact_end": 1},
            }
        on_req = kwargs.get("_on_request")
        if callable(on_req):
            on_req()
        raise BridgeConnectionError("connection dropped after POST")

    client._request = request  # type: ignore[method-assign]
    with pytest.raises(BridgeClientError) as refused:
        client.end_managed_exact("managed-original", "native-original")
    assert refused.value.status == 502
    assert isinstance(refused.value.detail, dict)
    assert refused.value.detail["code"] == "native_end_unconfirmed"
    assert calls == [
        ("GET", "/health"),
        ("POST", "/api/v1/sessions/managed-original/end/exact"),
    ]


def test_cli_end_bridge_resolves_submits_if_idle_and_refuses_cli_mux(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    manager, session, _acp, _marker = _make_local_session(tmp_path, tmp_db)
    client = BridgeClient("http://fixture", token="fixture")
    posts: list[tuple[str, Any]] = []

    with TestClient(_api(manager)) as api:
        def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
            if path == "/health":
                return {
                    "protocol_version": HTTP_PROTOCOL_VERSION,
                    "min_protocol_version": 1,
                    "capabilities": {"bridge_inventory": 2, "managed_exact_end": 1},
                }
            if path == "/api/v1/bridges":
                assert kwargs["params"] == {"project": "example", "local_only": "true"}
                return {
                    "version": 1,
                    "complete": True,
                    "sources": {},
                    "bridges": [
                        {
                            "handle": "wt-example",
                            "worktree_id": "wt-example",
                            "session_id": "native-original",
                            "managed_session_id": session.session_id,
                            "status": "idle",
                            "control": "managed",
                        },
                        {
                            "handle": "wt-cli",
                            "worktree_id": "wt-cli",
                            "session_id": "native-cli-only",
                            "managed_session_id": None,
                            "status": "running",
                            "control": "live",
                        },
                    ],
                }
            posts.append((path, body))
            response = api.request(method, path, json=body)
            if response.status_code >= 400:
                raise BridgeClientError(response.status_code, response.json().get("detail"))
            return response.json()

        monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)
        monkeypatch.setattr(cli, "_PROJECT_OVERRIDE", None)
        monkeypatch.setattr(cli, "_PROJECT_ROUTED", False)
        monkeypatch.setattr(client, "_request", request)
        monkeypatch.delenv("AGENT_WORKTREES_PROJECT_ROUTED", raising=False)

        # CLI/mux bridge without managed_session_id and without control/registration refused cleanly.
        with pytest.raises(SystemExit) as refused_cli:
            cli.main(["--json", "--project", "example", "end", "--bridge", "native-cli-only"])
        assert refused_cli.value.code == 1
        err_payload = json.loads(capsys.readouterr().out)
        assert err_payload["reason"] == "bridge_end_unavailable"
        assert err_payload["native_session_id"] == "native-cli-only"
        assert posts == []

        # Managed bridge refuses --force with exit code 2 and sends no POST.
        with pytest.raises(SystemExit) as refused_force:
            cli.main(["--json", "--project", "example", "end", "--bridge", "--force", "native-original"])
        assert refused_force.value.code == 2
        force_payload = json.loads(capsys.readouterr().out)
        assert force_payload["reason"] == "bridge_end_force_unsupported"
        assert posts == []

        # Managed bridge with --if-idle succeeds and releases assignment.
        cli.main(["--json", "--project", "example", "end", "--bridge", "--if-idle", "native-original"])

    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "session_id": "managed-original",
        "native_session_id": "native-original",
        "status": "ended",
        "assignment_released": True,
        "history_preserved": True,
    }
    assert posts == [(
        "/api/v1/sessions/managed-original/end/exact",
        {"native_session_id": "native-original", "if_idle": True},
    )]


def test_cli_end_bridge_enforces_single_shared_command_deadline(
    monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    now = [100.0]
    monkeypatch.setattr("agent_bridge.client_read_budget.time.monotonic", lambda: now[0])
    client = BridgeClient("http://fixture", token="fixture")
    posts: list[str] = []

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"bridge_inventory": 2, "managed_exact_end": 1},
            }
        if path == "/api/v1/bridges":
            now[0] += 35.0  # exhaust the 30s command_deadline during resolution
            return {
                "version": 1,
                "complete": True,
                "sources": {},
                "bridges": [{
                    "handle": "wt-example",
                    "worktree_id": "wt-example",
                    "session_id": "native-original",
                    "managed_session_id": "managed-original",
                    "status": "idle",
                    "control": "managed",
                }],
            }
        posts.append(path)
        raise AssertionError("POST must not run after shared command_deadline expired")

    monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)
    monkeypatch.setattr(cli, "_PROJECT_OVERRIDE", None)
    monkeypatch.setattr(cli, "_PROJECT_ROUTED", False)
    monkeypatch.setattr(client, "_request", request)
    monkeypatch.delenv("AGENT_WORKTREES_PROJECT_ROUTED", raising=False)

    with pytest.raises(SystemExit) as expired:
        cli.main(["--json", "--project", "example", "end", "--bridge", "native-original"])
    assert expired.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["reason"] == "bridge_end_unavailable"
    assert posts == []


def test_cli_end_bridge_rejects_incompatible_flags_and_preserves_legacy_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad_argv in (
        ["end", "--all-projects", "s1"],
        ["end", "--machine", "box", "s1"],
        ["end", "--namespace", "worktree", "s1"],
    ):
        with pytest.raises(SystemExit) as rejected:
            cli.main(bad_argv)
        assert rejected.value.code == 2

    # Plain legacy end still routes to client.end_session without bridge resolution.
    legacy_calls: list[tuple[str, bool, bool]] = []

    class _LegacyClient:
        def end_session(
            self, sid: str, *, force: bool = False, if_idle: bool = False,
        ) -> None:
            legacy_calls.append((sid, force, if_idle))

    monkeypatch.setattr(cli, "_get_client", lambda **_kw: _LegacyClient())
    cli.main(["end", "legacy-1", "--if-idle"])
    cli.main(["end", "--legacy-selector", "legacy-2", "--force"])
    assert legacy_calls == [("legacy-1", False, True), ("legacy-2", True, False)]
