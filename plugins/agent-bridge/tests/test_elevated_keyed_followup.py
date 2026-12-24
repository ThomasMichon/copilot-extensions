"""End-to-end tests for keyed follow-up after resuming an elevated Windows singleton."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge import __main__ as cli
from agent_bridge import managed_messages
from agent_bridge.bridge_inventory import select_bridge
from agent_bridge.client import BridgeClient, BridgeClientError
from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.native_bound_prompt import submit_native_bound_prompt
from agent_bridge.protocol import (
    HTTP_PROTOCOL_VERSION,
    NATIVE_SEND_NO_RESUME_CAPABILITY,
    NATIVE_SEND_NO_RESUME_CAPABILITY_VERSION,
)
from agent_bridge.routes.sessions import _session_info, router as sessions_router
from agent_bridge.send_outcome import SendRefused
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.singleton_anchor import SingletonRepo
from agent_bridge.singleton_resume import resume_singleton_anchor
from agent_bridge.transport import SpawnTarget

_BRIDGE_ID = "primary-0001"
_RELAY_ACP_ID = "e1e2a3b4c5d6"
_INNER_COPILOT_UUID = "11111111-2222-3333-4444-555555555555"
_PROJECT = "worker-repo"
_ANCHOR = f"{_PROJECT}@anchor"


def _make_elevated_singleton_session(
    manager: SessionManager,
    db: Database,
    client: Mock | None,
    *,
    status: SessionStatus,
    repo_path: str,
) -> Session:
    target = SpawnTarget(
        type="command",
        spawn_command=[
            "python.exe",
            "-m",
            "agent_bridge",
            "acp-connect",
            f"ws://127.0.0.1:59123/acp/{_PROJECT}",
            "--stdio",
        ],
        cwd=repo_path,
        project=_PROJECT,
        worktree_id=_ANCHOR,
        explicit_cwd=True,
        elevated=True,
    )
    now = time.time()
    db.create_session(
        _BRIDGE_ID,
        "elevated-worker",
        _PROJECT,
        repo_path,
        "command",
        status.value,
        now,
        target_json=target.to_json(),
        acp_session_id=_RELAY_ACP_ID,
    )
    session = Session(
        session_id=_BRIDGE_ID,
        name="elevated-worker",
        target=target,
        agent_name=_PROJECT,
    )
    session.status = status
    session.acp_session_id = _RELAY_ACP_ID
    session.client = client
    session.event_log = EventLog(db=db, session_id=_BRIDGE_ID)
    session.created_at = now
    session.updated_at = now
    manager._sessions[_BRIDGE_ID] = session
    manager._run_prompt = AsyncMock()  # type: ignore[method-assign]
    return session


class _TestApiBridgeClient(BridgeClient):
    """BridgeClient backed directly by FastAPI TestClient for full route testing."""

    def __init__(self, api: TestClient, bridge_row: dict[str, Any]) -> None:
        super().__init__(base_url="http://127.0.0.1:4770", token="test-token")
        self._api = api
        self._bridge_row = bridge_row
        self._health_payload: dict[str, Any] = {
            "status": "ok",
            "protocol_version": HTTP_PROTOCOL_VERSION,
            "min_protocol_version": HTTP_PROTOCOL_VERSION,
            "capabilities": {
                "bridge_inventory": 3,
                managed_messages.CAPABILITY: 1,
                NATIVE_SEND_NO_RESUME_CAPABILITY: NATIVE_SEND_NO_RESUME_CAPABILITY_VERSION,
            },
        }
        self.turn_post_paths: list[str] = []

    def health(self, *, timeout: float | None = None) -> dict[str, Any]:
        del timeout
        return dict(self._health_payload)

    def _raw_health(self) -> dict[str, Any]:
        return dict(self._health_payload)

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        params: dict[str, Any] | list[tuple[str, Any]] | None = None,
        request_timeout: float | None = None,
        allow_retry: bool = True,
        **_kwargs: Any,
    ) -> dict[str, Any] | None:
        del allow_retry, request_timeout
        if path == "/health":
            return dict(self._health_payload)
        if "/turns/" in path:
            self.turn_post_paths.append(path)
        resp = self._api.request(method, path, json=body, params=params)
        if resp.status_code >= 400:
            detail: Any
            try:
                detail = resp.json().get("detail", resp.text)
            except ValueError:
                detail = resp.text
            raise BridgeClientError(resp.status_code, detail)
        if not resp.content:
            return None
        return cast("dict[str, Any] | None", resp.json())

    def resolve_live_session(self, handle: str, *, qualified_peer: bool = False) -> dict[str, Any]:
        del handle, qualified_peer
        return {}

    def resolve_bridge(
        self,
        handle: str,
        *,
        project: str | None = None,
        machine: str | None = None,
        namespace: str | None = None,
        all_projects: bool = False,
        hosts: list[str] | None = None,
        local_only: bool = False,
    ) -> dict[str, Any]:
        del machine, namespace, hosts, local_only
        if not all_projects and project != _PROJECT:
            raise BridgeClientError(404, {"reason": "bridge_not_found", "selector": handle})
        report = {
            "bridges": [dict(self._bridge_row)],
            "sources": {"managed": {"availability": "available"}},
            "complete": True,
            "complete_strict": True,
        }
        return select_bridge(report, handle)


@pytest.mark.asyncio
async def test_elevated_singleton_strict_resume_preserves_relay_acp_id_and_inventory_selection(
    session_manager: SessionManager,
    tmp_db: Database,
    mock_acp_client: Mock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / _PROJECT
    repo_dir.mkdir()
    session = _make_elevated_singleton_session(
        session_manager,
        tmp_db,
        None,
        status=SessionStatus.STOPPED,
        repo_path=str(repo_dir),
    )

    async def _fake_resume(
        session_id: str,
        *,
        drain: bool = True,
        allow_recreate: bool = False,
    ) -> Session:
        assert session_id == _BRIDGE_ID
        assert drain is False
        assert allow_recreate is False
        session.status = SessionStatus.IDLE
        session.client = mock_acp_client
        tmp_db.update_session_status(_BRIDGE_ID, SessionStatus.IDLE.value, time.time())
        return session

    monkeypatch.setattr(session_manager, "resume_session", _fake_resume)
    monkeypatch.setattr(
        "agent_bridge.singleton_resume.find_singleton_repo",
        lambda name: SingletonRepo(name=_PROJECT, path=str(repo_dir)) if name == _PROJECT else None,
    )
    monkeypatch.setattr("agent_bridge.hosting_policy.require_path_hosting", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "agent_bridge.routes.worktrees._resolve_already_live",
        AsyncMock(return_value=False),
    )

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(session_manager=session_manager, db=tmp_db)),
    )
    resumed = await resume_singleton_anchor(_ANCHOR, request, "acp", strict=True)

    assert resumed.session_id == _BRIDGE_ID
    assert resumed.acp_session_id == _RELAY_ACP_ID
    assert resumed.elevated is True
    assert resumed.target_type == "command"
    assert resumed.status == SessionStatus.IDLE

    row = {
        "handle": _ANCHOR,
        "session_id": resumed.acp_session_id,
        "managed_session_id": resumed.session_id,
        "registered_session_id": None,
        "retained_managed_session_id": None,
        "worktree_id": _ANCHOR,
        "project": _PROJECT,
        "status": "running",
        "live": True,
        "control": "registered",
        "control_reason": None,
    }
    report = {"bridges": [row], "sources": {}, "complete": True, "complete_strict": True}
    for selector in (_BRIDGE_ID, _RELAY_ACP_ID, _ANCHOR):
        selected = select_bridge(report, selector)
        assert selected["bridge"]["managed_session_id"] == _BRIDGE_ID
        assert selected["bridge"]["session_id"] == _RELAY_ACP_ID


def test_keyed_followup_after_elevated_resume_rejects_legacy_and_inner_uuid_then_recovers_with_same_key(
    session_manager: SessionManager,
    tmp_db: Database,
    mock_acp_client: Mock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    durable = tmp_path / "durable"
    durable.mkdir()
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "agent-home"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    repo_dir = tmp_path / _PROJECT
    repo_dir.mkdir()
    session = _make_elevated_singleton_session(
        session_manager,
        tmp_db,
        mock_acp_client,
        status=SessionStatus.IDLE,
        repo_path=str(repo_dir),
    )
    info = _session_info(session, session_manager)

    app = FastAPI()
    app.state.session_manager = session_manager
    app.state.db = tmp_db
    app.include_router(sessions_router)
    api = TestClient(app)

    bridge_row = {
        "handle": _ANCHOR,
        "session_id": info.acp_session_id,
        "managed_session_id": info.session_id,
        "registered_session_id": None,
        "retained_managed_session_id": None,
        "worktree_id": _ANCHOR,
        "project": _PROJECT,
        "status": "running",
        "live": True,
        "control": "registered",
        "control_reason": None,
    }
    test_client = _TestApiBridgeClient(api, bridge_row)
    monkeypatch.setattr(cli, "_get_client", lambda *_a, **_k: test_client)
    monkeypatch.setattr(cli, "_caller_id_for", lambda _a: "caller-verify")
    monkeypatch.setattr(session_manager, "_kick_pending_drain", AsyncMock())

    # 1. --legacy-selector --key fails closed with unkeyed_admission_target (exit 2)
    #    and guides the caller to omit --legacy-selector with exact Bridge ID + --project.
    with pytest.raises(SystemExit) as legacy_exc:
        cli.main(
            [
                "--json",
                "--project",
                _PROJECT,
                "send",
                _BRIDGE_ID,
                "verify state",
                "--legacy-selector",
                "--key",
                "elev-verify-k1",
            ]
        )
    assert legacy_exc.value.code == 2
    legacy_out = json.loads(capsys.readouterr().out)
    assert legacy_out["outcome"] == "refused_invalid"
    assert legacy_out["reason"] == "unkeyed_admission_target"
    assert legacy_out["retryable"] is False
    assert "omit --legacy-selector" in legacy_out["error"]
    assert session.turn_count == 0

    # 2. --expected-native-session-id <inner-copilot-uuid> --no-resume --key fails closed
    #    with expected_native_mismatch (exit 69, retryable=false) before any turn POST,
    #    and explains the elevated relay ID boundary and recovery without dropping --key.
    with pytest.raises(SystemExit) as mismatch_exc:
        cli.main(
            [
                "--json",
                "--project",
                _PROJECT,
                "send",
                _BRIDGE_ID,
                "verify state",
                "--key",
                "elev-verify-k1",
                "--expected-native-session-id",
                _INNER_COPILOT_UUID,
                "--no-resume",
            ]
        )
    assert mismatch_exc.value.code == 69
    mismatch_out = json.loads(capsys.readouterr().out)
    assert mismatch_out["outcome"] == "refused_unavailable"
    assert mismatch_out["reason"] == "expected_native_mismatch"
    assert mismatch_out["retryable"] is False
    assert _RELAY_ACP_ID in mismatch_out["error"]
    assert _INNER_COPILOT_UUID in mismatch_out["error"]
    assert f"send {_BRIDGE_ID} --key <key>" in mismatch_out["error"]
    assert test_client.turn_post_paths == []
    assert session.turn_count == 0

    # 3. Recover with the SAME --key on the SAME conversation via default exact --bridge
    #    selection (no --legacy-selector, no --expected-native-session-id, no --no-resume).
    cli.main(
        [
            "--json",
            "--project",
            _PROJECT,
            "send",
            _BRIDGE_ID,
            "verify state",
            "--key",
            "elev-verify-k1",
        ]
    )
    ok_out = json.loads(capsys.readouterr().out)
    assert ok_out["outcome"] == "queued"
    assert ok_out["accepted"] is True
    assert ok_out["session_id"] == _BRIDGE_ID
    assert ok_out["native_session_id"] == _RELAY_ACP_ID
    assert ok_out["idempotency_key"] == "elev-verify-k1"
    queue_id = int(ok_out["queue_id"])

    # Consumer handoff validates the relay acp_session_id and commits without mismatch.
    with tmp_db._runtime_transaction(write=True, full_sync=True) as conn:
        assert managed_messages.consume(conn, _BRIDGE_ID, queue_id, 0, _RELAY_ACP_ID) is True
    receipt_row = tmp_db.execute_read(
        "SELECT state, turn_index FROM managed_message_receipts WHERE queue_id=?",
        (queue_id,),
    )[0]
    assert receipt_row["state"] == "handoff_committed"
    assert receipt_row["turn_index"] == 0

    # 4. Replaying the exact same --key replays cleanly without adding another queue entry.
    cli.main(
        [
            "--json",
            "--project",
            _PROJECT,
            "send",
            _BRIDGE_ID,
            "verify state",
            "--key",
            "elev-verify-k1",
        ]
    )
    replay_out = json.loads(capsys.readouterr().out)
    assert replay_out["queue_id"] == queue_id
    assert len(tmp_db.execute_read("SELECT * FROM managed_message_receipts")) == 1


def test_keyed_native_bound_no_resume_accepts_primary_relay_acp_id_on_elevated_session(
    session_manager: SessionManager,
    tmp_db: Database,
    mock_acp_client: Mock,
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / _PROJECT
    repo_dir.mkdir()
    session = _make_elevated_singleton_session(
        session_manager,
        tmp_db,
        mock_acp_client,
        status=SessionStatus.IDLE,
        repo_path=str(repo_dir),
    )
    app = FastAPI()
    app.state.session_manager = session_manager
    app.state.db = tmp_db
    app.include_router(sessions_router)
    api = TestClient(app)

    test_client = _TestApiBridgeClient(api, {})
    result = submit_native_bound_prompt(
        test_client,
        _BRIDGE_ID,
        "verify via primary relay fence",
        expected_native_session_id=_RELAY_ACP_ID,
        caller_id="caller-verify",
        idempotency_key="relay-fence-k1",
        no_resume=True,
    )
    assert result["session_id"] == _BRIDGE_ID
    assert result["native_session_id"] == _RELAY_ACP_ID
    assert result["invocation_key"] == "relay-fence-k1"
    assert result["admission"] == "accepted"
    assert result["turn_index"] == 0
    assert session.turn_count == 1


@pytest.mark.parametrize(
    ("elevated_flag", "target_type", "actual_acp_id"),
    [
        (False, "local", "short-non-elev"),
        (True, "command", "22222222-3333-4444-5555-666666666666"),
    ],
)
def test_non_elevated_and_posix_full_uuid_mismatch_keep_standard_error(
    elevated_flag: bool,
    target_type: str,
    actual_acp_id: str,
) -> None:
    client = Mock(spec=BridgeClient)
    client.daemon_supports.return_value = True
    client.health.return_value = {
        "protocol_version": HTTP_PROTOCOL_VERSION,
        "capabilities": {
            NATIVE_SEND_NO_RESUME_CAPABILITY: NATIVE_SEND_NO_RESUME_CAPABILITY_VERSION,
        },
    }
    client._base = "http://127.0.0.1:4770"
    client.get_session.return_value = {
        "session_id": _BRIDGE_ID,
        "acp_session_id": actual_acp_id,
        "elevated": elevated_flag,
        "target_type": target_type,
        "project": _PROJECT,
    }

    with pytest.raises(SendRefused) as exc_info:
        submit_native_bound_prompt(
            client,
            _BRIDGE_ID,
            "verify",
            expected_native_session_id=_INNER_COPILOT_UUID,
            caller_id="caller-verify",
            idempotency_key="std-mismatch-k1",
            no_resume=True,
        )
    assert exc_info.value.reason == "expected_native_mismatch"
    assert exc_info.value.retryable is False
    assert exc_info.value.error == "native send target does not match the retained conversation"
