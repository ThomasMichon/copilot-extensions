"""``caller_session_id``: the Copilot session that created a bridge session.

Covers env capture in the CLI, validation, the additive v25 schema migration,
the DB round trip, exposure next to ``caller_id`` in the HTTP session rows
(list, detail, status) that ``agent-bridge --json sessions`` prints and in the
create response, the client's HTTP-protocol gate against older daemons, and
the real ``SessionManager`` start / rehydrate / handoff paths.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge import __main__ as m
from agent_bridge import caller_session
from agent_bridge.app import create_app
from agent_bridge.caller_session import (
    CALLER_SESSION_ENV,
    MAX_CALLER_SESSION_ID_LENGTH,
    caller_session_id_from_env,
    normalize_caller_session_id,
)
from agent_bridge.client import BridgeClient
from agent_bridge.db import SCHEMA_VERSION, Database
from agent_bridge.models import ServiceConfig, StartSessionResponse
from agent_bridge.persisted_session_views import persisted_session_info
from agent_bridge.protocol import CALLER_SESSION_ID_PROTOCOL_VERSION
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_start_cli import _start_agent_session
from agent_bridge.session_start_models import StartSessionRequest
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

SID = "3f2a9c1e-7b4d-4e8a-9c0f-1a2b3c4d5e6f"


# -- validation + env capture -------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (SID, SID),
        (f"  {SID}\n", SID),
        ("session_1.a:b@c-d", "session_1.a:b@c-d"),
        (None, None),
        ("", None),
        ("   ", None),
        ("-leading-dash", None),
        ("has space", None),
        ("semi;colon", None),
        ("a/b", None),
        ("x" * (MAX_CALLER_SESSION_ID_LENGTH + 1), None),
        (12345, None),
    ],
)
def test_normalize_caller_session_id(value: object, expected: str | None) -> None:
    assert normalize_caller_session_id(value) == expected


def test_env_capture_present_absent_invalid() -> None:
    assert caller_session_id_from_env({CALLER_SESSION_ENV: SID}) == SID
    assert caller_session_id_from_env({}) is None
    assert caller_session_id_from_env({CALLER_SESSION_ENV: ""}) is None
    assert caller_session_id_from_env({CALLER_SESSION_ENV: "bad id!"}) is None


def test_env_capture_reads_process_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CALLER_SESSION_ENV, SID)
    assert m._get_caller_session_id() == SID
    monkeypatch.delenv(CALLER_SESSION_ENV)
    assert m._get_caller_session_id() is None


# -- CLI create path ----------------------------------------------------------


class _RecordingClient:
    def __init__(self) -> None:
        self.started: list[dict[str, Any]] = []

    def list_agents(self) -> list[dict[str, Any]]:
        return []

    def list_sessions(self, *, status: str | None = None) -> list[dict[str, Any]]:
        return []

    def start_session(self, **kwargs: Any) -> dict[str, str]:
        self.started.append(kwargs)
        return {"session_id": "fresh-sid", "name": "neat-forge"}


@pytest.fixture
def _cli(monkeypatch: pytest.MonkeyPatch) -> _RecordingClient:
    monkeypatch.setattr(m, "_get_caller_id", lambda: "host-A")
    monkeypatch.setattr(m, "_wait_for_idle", lambda *a, **k: None)
    return _RecordingClient()


@pytest.mark.parametrize(
    ("env_value", "expected"),
    [(SID, SID), (None, None), ("", None), ("not valid!", None)],
)
def test_cli_create_captures_env(
    monkeypatch: pytest.MonkeyPatch, _cli: _RecordingClient, env_value: str | None,
    expected: str | None,
) -> None:
    if env_value is None:
        monkeypatch.delenv(CALLER_SESSION_ENV, raising=False)
    else:
        monkeypatch.setenv(CALLER_SESSION_ENV, env_value)
    sid = _start_agent_session(_cli, "codespace:cs", force_new=True)
    assert sid == "fresh-sid"  # never fails the command
    assert _cli.started[0]["caller_session_id"] == expected
    assert _cli.started[0]["caller_id"] == "host-A"


def test_client_start_session_body_carries_field() -> None:
    client = BridgeClient("http://127.0.0.1:0", "t")
    client._daemon_proto = (CALLER_SESSION_ID_PROTOCOL_VERSION, 1)
    with patch.object(client, "_request", return_value={}) as req:
        client.start_session(agent="a", caller_id="c", caller_session_id=SID)
        client.start_session(agent="a", caller_id="c")
    assert req.call_args_list[0].args[2]["caller_session_id"] == SID
    assert "caller_session_id" not in req.call_args_list[1].args[2]


@pytest.mark.parametrize(
    "daemon_proto", [(CALLER_SESSION_ID_PROTOCOL_VERSION - 1, 1), (0, 0)],
)
def test_client_omits_field_for_older_daemon_and_warns_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    daemon_proto: tuple[int, int],
) -> None:
    """An older (or unversioned) daemon would silently ignore the field, so the
    client omits it, still creates the session, and says so exactly once."""
    monkeypatch.setattr(caller_session, "_unsupported_warned", False)
    client = BridgeClient("http://127.0.0.1:0", "t")
    client._daemon_proto = daemon_proto
    with patch.object(client, "_request", return_value={}) as req:
        client.start_session(agent="a", caller_id="c", caller_session_id=SID)
        client.start_session(agent="a", caller_id="c", caller_session_id=SID)
    for call in req.call_args_list:
        assert "caller_session_id" not in call.args[2]
        assert call.args[2]["caller_id"] == "c"
    err = capsys.readouterr().err
    assert err.count("predates caller_session_id") == 1
    assert f"v{CALLER_SESSION_ID_PROTOCOL_VERSION}" in err


def test_client_skips_protocol_probe_without_field() -> None:
    """No caller session id -> no /health probe is spent on the gate."""
    client = BridgeClient("http://127.0.0.1:0", "t")
    with patch.object(client, "_request", return_value={}) as req, \
            patch.object(client, "daemon_protocol") as proto:
        client.start_session(agent="a", caller_id="c")
    proto.assert_not_called()
    assert req.call_count == 1


def test_response_model_defaults_field_to_none() -> None:
    resp = StartSessionResponse(session_id="s", name="n", status=SessionStatus.IDLE)
    assert resp.caller_session_id is None


def test_request_model_tolerates_absent_field() -> None:
    assert StartSessionRequest(agent="a").caller_session_id is None
    assert StartSessionRequest(agent="a", caller_session_id=SID).caller_session_id == SID


# -- DB: migration + round trip ----------------------------------------------


def _session_columns(path: Path) -> set[str]:
    conn = sqlite3.connect(str(path))
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    finally:
        conn.close()


def test_migrates_existing_v24_database(tmp_path: Path) -> None:
    path = tmp_path / "v24.db"
    conn = sqlite3.connect(str(path))
    try:
        # Use the v24 seed tables, not a current inbox schema with a v24 label.
        conn.executescript("""
            CREATE TABLE schema_version (version INTEGER NOT NULL);
            INSERT INTO schema_version VALUES (24);
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                agent_name TEXT,
                caller_id TEXT,
                target_dir TEXT,
                target_type TEXT NOT NULL DEFAULT 'local',
                target_json TEXT,
                status TEXT NOT NULL DEFAULT 'created',
                pid INTEGER,
                acp_session_id TEXT,
                config_json TEXT,
                context_size INTEGER,
                context_used INTEGER,
                usage_model TEXT,
                last_usage_at REAL,
                predecessor_id TEXT,
                successor_id TEXT,
                handoff_at REAL,
                background_recovery_enabled INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            INSERT INTO sessions (id, name, caller_id, created_at, updated_at)
            VALUES ('old', 'legacy', '/wt', 1.0, 1.0);
        """)
    finally:
        conn.close()
    assert "caller_session_id" not in _session_columns(path)

    db = Database(str(path))
    try:
        assert "caller_session_id" in _session_columns(path)
        probe = sqlite3.connect(str(path))
        try:
            version = probe.execute("SELECT version FROM schema_version").fetchone()[0]
        finally:
            probe.close()
        assert version == SCHEMA_VERSION
        old = db.get_session("old")
        assert old is not None
        assert old["caller_id"] == "/wt"
        assert old["caller_session_id"] is None
    finally:
        db.close()


def test_db_round_trip(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "rt.db"))
    try:
        db.create_session(
            session_id="s1", name="n", agent_name="a", target_dir="/r",
            target_type="local", status="idle", now=1.0,
            caller_id="/wt", caller_session_id=SID,
        )
        row = db.get_session("s1")
        assert row is not None
        assert row["caller_id"] == "/wt"
        assert row["caller_session_id"] == SID
    finally:
        db.close()


# -- HTTP exposure -------------------------------------------------------------


@pytest.fixture
def http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[FastAPI, TestClient]]:
    monkeypatch.setenv(
        "AGENT_WORKTREES_PROJECTS_YAML", str(tmp_path / "none-projects.yaml"),
    )
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path / "bridge"))
    cfg = ServiceConfig(port=0, bind="127.0.0.1", db_path=str(tmp_path / "t.db"))
    app = create_app(config=cfg, token="test-token")
    with TestClient(app) as c:
        c.headers["Authorization"] = "Bearer test-token"
        yield app, c


def test_live_session_rows_expose_field(http: tuple[FastAPI, TestClient]) -> None:
    app, c = http
    session = Session(
        "live-1", "reviewer", SpawnTarget(type="local", cwd="/repo"),
        caller_id="/wt", caller_session_id=SID,
    )
    session.status = SessionStatus.IDLE
    app.state.session_manager._sessions[session.session_id] = session

    listed = c.get("/api/v1/sessions").json()["sessions"]
    row = next(s for s in listed if s["session_id"] == "live-1")
    assert row["caller_id"] == "/wt"
    assert row["caller_session_id"] == SID
    detail = c.get("/api/v1/sessions/live-1").json()
    assert detail["caller_session_id"] == SID
    status = c.get("/api/v1/sessions/live-1/status").json()
    assert status["caller_session_id"] == SID


def test_create_route_round_trip(http: tuple[FastAPI, TestClient]) -> None:
    """POST with the field -> persisted -> listed; an invalid value is dropped."""
    app, c = http
    app.state.resolver = MagicMock()
    app.state.resolver.resolve_async = AsyncMock(
        return_value=SpawnTarget(type="local", cwd="/repo", project="p")
    )
    mgr = app.state.session_manager
    started: list[dict[str, Any]] = []

    async def _fake_start(target: SpawnTarget, **kwargs: Any) -> Session:
        started.append(kwargs)
        n = len(started)
        session = Session(
            f"new-{n}", f"name-{n}", target,
            agent_name=kwargs.get("agent_name"),
            caller_id=kwargs.get("caller_id"),
            caller_session_id=normalize_caller_session_id(
                kwargs.get("caller_session_id")
            ),
        )
        session.status = SessionStatus.IDLE
        mgr._sessions[session.session_id] = session
        mgr.db.create_session(
            session_id=session.session_id, name=session.name, agent_name=None,
            target_dir=target.cwd, target_type=target.type, status="idle",
            now=1.0, caller_id=session.caller_id,
            caller_session_id=session.caller_session_id,
        )
        return session

    with patch.object(mgr, "start_session", side_effect=_fake_start):
        ok = c.post(
            "/api/v1/sessions",
            json={"agent": "a", "caller_id": "/wt", "caller_session_id": SID,
                  "force_new": True},
        )
        bad = c.post(
            "/api/v1/sessions",
            json={"agent": "a", "caller_id": "/wt2",
                  "caller_session_id": "bad id!", "force_new": True},
        )
        # Caller-affinity reuse: the response echoes the reused session's
        # recorded caller session, not the new request's.
        reused = c.post(
            "/api/v1/sessions",
            json={"agent": "a", "caller_id": "/wt", "caller_session_id": "other-1"},
        )
    assert ok.status_code == 201, ok.text
    assert bad.status_code == 201, bad.text
    assert reused.status_code == 201, reused.text
    assert started[0]["caller_session_id"] == SID
    assert len(started) == 2
    assert ok.json()["caller_session_id"] == SID
    assert bad.json()["caller_session_id"] is None
    assert reused.json()["session_id"] == "new-1"
    assert reused.json()["caller_session_id"] == SID
    by_id = {s["session_id"]: s for s in c.get("/api/v1/sessions").json()["sessions"]}
    assert by_id["new-1"]["caller_session_id"] == SID
    assert by_id["new-2"]["caller_session_id"] is None
    persisted = mgr.db.get_session("new-1")
    assert persisted is not None
    assert persisted["caller_session_id"] == SID


def test_persisted_rows_expose_field(http: tuple[FastAPI, TestClient]) -> None:
    """A session known only from the DB (e.g. after a restart) still shows it."""
    app, _ = http
    db = app.state.session_manager.db
    db.create_session(
        session_id="cold-1", name="n", agent_name=None, target_dir="/r",
        target_type="local", status="stopped", now=1.0,
        caller_id="/wt", caller_session_id=SID,
    )
    row = db.get_session("cold-1")
    assert row is not None
    info = persisted_session_info(row, daemon_running=False)
    assert info.caller_id == "/wt"
    assert info.caller_session_id == SID


# -- Remote-venue CLI -> local daemon -> listing (integration) -----------------


class _InProcessClient(BridgeClient):
    """A real BridgeClient whose HTTP goes to the in-process daemon app."""

    def __init__(self, http_client: TestClient) -> None:
        super().__init__("http://127.0.0.1:0", "test-token")
        self._http = http_client

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        params: dict[str, Any] | list[tuple[str, Any]] | None = None,
        request_timeout: float | None = None,
        allow_retry: bool = True,
        _endpoint: str | None = None,
    ) -> dict[str, Any] | None:
        from agent_bridge.client import BridgeClientError

        resp = self._http.request(method, path, json=body, params=params)
        if resp.status_code >= 400:
            raise BridgeClientError(resp.status_code, resp.text)
        return None if resp.status_code == 204 else resp.json()


@pytest.mark.parametrize(
    ("agent", "target"),
    [
        ("codespace:demo", SpawnTarget(type="command", project="p")),
        ("ssh:devbox", SpawnTarget(type="ssh", host="devbox", project="p")),
    ],
)
@pytest.mark.parametrize("verb", ["create", "send"])
def test_remote_venue_cli_records_caller_session(
    http: tuple[FastAPI, TestClient], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], agent: str, target: SpawnTarget, verb: str,
) -> None:
    """A local CLI create/send against a remote venue is served by the LOCAL
    daemon, so the caller session lands on the local row and is listed by
    ``agent-bridge --json sessions`` and ``GET /api/v1/sessions``."""
    from agent_bridge import session_maintenance_cli, session_targeting_cli

    app, c = http
    app.state.resolver = MagicMock()
    app.state.resolver.resolve_async = AsyncMock(return_value=target)
    mgr = app.state.session_manager

    async def _fake_spawn(spawn_target: SpawnTarget, **kwargs: Any) -> Session:
        session = Session(
            "remote-1", "remote-name", spawn_target,
            agent_name=kwargs.get("agent_name"),
            caller_id=kwargs.get("caller_id"),
            caller_session_id=normalize_caller_session_id(
                kwargs.get("caller_session_id")
            ),
        )
        session.status = SessionStatus.IDLE
        mgr._sessions[session.session_id] = session
        return session

    client = _InProcessClient(c)
    monkeypatch.setattr(client, "list_agents", lambda: [{"name": agent}])
    monkeypatch.setattr(m, "_get_client", lambda **_: client)
    monkeypatch.setattr(m, "_get_caller_id", lambda: "/wt")
    monkeypatch.setattr(m, "_wait_for_idle", lambda *a, **k: None)
    monkeypatch.setattr(m, "_submit_and_stream", lambda *a, **k: None)
    monkeypatch.setattr(session_targeting_cli, "_mark_resume_if_behind", lambda *a, **k: False)
    monkeypatch.setenv(CALLER_SESSION_ENV, SID)

    args = argparse.Namespace(
        target=agent, prompt="hello", prompt_file=None, json=False,
        caller=None, force=False, new=False, cli=False, detach=False,
        charter=None, model=None, effort=None, target_dir=None,
        worktree_id=None, session_id_file=None, min_daemon_protocol=None,
        expected_session_id=None, full_history=False,
    )
    with patch.object(mgr, "start_session", side_effect=_fake_spawn) as spawn:
        getattr(session_targeting_cli, f"_cmd_{verb}")(args)
    assert spawn.call_args.kwargs["caller_session_id"] == SID

    row = next(
        s for s in c.get("/api/v1/sessions").json()["sessions"]
        if s["session_id"] == "remote-1"
    )
    assert (row["caller_id"], row["caller_session_id"]) == ("/wt", SID)

    capsys.readouterr()
    session_maintenance_cli._cmd_sessions(argparse.Namespace(status=None, json=True))
    listed = json.loads(capsys.readouterr().out)
    assert {s["session_id"]: s["caller_session_id"] for s in listed} == {
        "remote-1": SID,
    }


# -- Real SessionManager paths (only spawn / ACP are stubbed) ------------------


@pytest.fixture
def _real_spawn(mock_acp_client: MagicMock) -> Iterator[None]:
    """Stub only the process spawn + ACP transport; the real
    ``SessionManager.start_session`` / ``handoff_session`` run unchanged."""
    proc = MagicMock()
    proc.proc = MagicMock(pid=12345, returncode=None)
    proc.proc.stderr.readline = AsyncMock(return_value=b"")

    async def _fake_host_connect(
        self: SessionManager, target: SpawnTarget, **kwargs: Any,
    ) -> tuple[MagicMock, str]:
        return mock_acp_client, mock_acp_client.acp_session_id

    with patch("agent_bridge.session_manager.spawn", return_value=proc), \
            patch("agent_bridge.session_manager.AcpClient",
                  return_value=mock_acp_client), \
            patch.object(
                SessionManager, "_connect_via_session_host", _fake_host_connect,
            ):
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize(("raw", "expected"), [(SID, SID), ("bad id!", None)])
async def test_real_start_session_normalizes_and_persists(
    session_manager: SessionManager, tmp_db: Database, spawn_target: SpawnTarget,
    _real_spawn: None, raw: str, expected: str | None,
) -> None:
    session = await session_manager.start_session(
        spawn_target, caller_id="/wt", caller_session_id=raw,
    )
    assert session.caller_session_id == expected
    row = tmp_db.get_session(session.session_id)
    assert row is not None
    assert row["caller_session_id"] == expected


def test_rehydrate_restores_caller_session_id(tmp_db: Database) -> None:
    tmp_db.create_session(
        session_id="cold-1", name="n", agent_name=None, target_dir="/r",
        target_type="local", status="idle", now=1.0,
        caller_id="/wt", caller_session_id=SID,
    )
    mgr = SessionManager(tmp_db)
    session = mgr._sessions["cold-1"]
    assert session.caller_id == "/wt"
    assert session.caller_session_id == SID


@pytest.mark.asyncio
async def test_handoff_successor_inherits_caller_session_id(
    session_manager: SessionManager, tmp_db: Database, spawn_target: SpawnTarget,
    _real_spawn: None,
) -> None:
    pred = await session_manager.start_session(
        spawn_target, caller_id="/wt", caller_session_id=SID,
    )
    succ = await session_manager.handoff_session(
        pred.session_id, seed_text="continue",
    )
    if succ._prompt_task is not None:
        await succ._prompt_task
    assert succ.session_id != pred.session_id
    assert succ.caller_session_id == SID
    row = tmp_db.get_session(succ.session_id)
    assert row is not None
    assert row["caller_session_id"] == SID