"""Phase 4 guarded placement admission, anchor break-glass, and lifecycle continuity tests."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from agent_bridge import __main__ as cli
from agent_bridge import managed_exact_end as exact_end
from agent_bridge import worktree_head
from agent_bridge.client import BridgeClient, BridgeClientError
from agent_bridge.db import Database
from agent_bridge.placement_admission import (
    CAPABILITY,
    PlacementAdmissionError,
    enforce_anchor_policy,
)
from agent_bridge.protocol import HTTP_PROTOCOL_VERSION
from agent_bridge.routes import health as health_routes
from agent_bridge.routes import sessions as sessions_route
from agent_bridge.runtime_custody import RuntimeInstallation, RuntimeProducer
from agent_bridge.session_manager import SessionManager
from agent_bridge.session_start_models import StartSessionRequest
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget
from agent_bridge.worktree_head import HeadInfo

pytestmark = pytest.mark.contract(
    "agent_bridge.placement_admission",
    "agent_bridge.routes.sessions",
    "agent_bridge.session_start",
)


@pytest.fixture(autouse=True)
def _block_worktree_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent zero-turn worktree cleanup from touching the host Worktrees registry."""
    monkeypatch.setattr(
        "agent_bridge.session_lifecycle._cleanup_worktree",
        AsyncMock(side_effect=AssertionError("test attempted host worktree cleanup")),
    )


def _patch_fake_local_spawn(
    monkeypatch: pytest.MonkeyPatch,
    *,
    acp_ids: list[str] | None = None,
) -> list[str]:
    """Patch local ACP spawn so SessionManager.start_session runs in-process without copilot."""
    issued = list(acp_ids or ["native-1", "native-2", "native-3"])
    created_natives: list[str] = []

    class _FakeAcpClient:
        def __init__(self, native_id: str) -> None:
            self.acp_session_id = native_id
            self._prompt_in_flight = False
            self._connection = None
            self._host_mode = False
            self._host_closer = None
            self._process = None
            self.has_active_background_tasks = False
            self.active_background_tasks: list[str] = []
            self.is_running = True
            self.pid = 4242
            self.start = AsyncMock()
            self.initialize = AsyncMock(return_value={})
            self.new_session = AsyncMock(return_value=native_id)

            async def _load_session(*args: Any, session_id: str | None = None, **kwargs: Any) -> str:
                loaded = session_id or (args[0] if args else native_id)
                self.acp_session_id = loaded
                return loaded

            self.load_session = AsyncMock(side_effect=_load_session)
            self.set_config_option = AsyncMock()
            self.stderr_tail = lambda: ""
            self.shutdown = AsyncMock()
            self.cancel_prompt = AsyncMock()
            self.send_prompt = AsyncMock(return_value="done")

    proc_handle = SimpleNamespace(pid=4242, returncode=None)
    fake_proc = SimpleNamespace(
        proc=proc_handle,
        process=proc_handle,
        close=AsyncMock(),
    )
    monkeypatch.setattr("agent_bridge.session_manager.spawn", AsyncMock(return_value=fake_proc))

    def fake_acp_client(*args: Any, **kwargs: Any) -> _FakeAcpClient:
        native_id = issued.pop(0) if issued else f"native-{len(created_natives) + 1}"
        created_natives.append(native_id)
        return _FakeAcpClient(native_id)

    async def fake_host_connect(
        self: SessionManager, target: SpawnTarget, **kwargs: Any,
    ) -> tuple[_FakeAcpClient, str]:
        client = fake_acp_client()
        return client, client.acp_session_id

    monkeypatch.setattr("agent_bridge.session_manager.AcpClient", fake_acp_client)
    monkeypatch.setattr(SessionManager, "_connect_via_session_host", fake_host_connect)
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    monkeypatch.setattr(
        "agent_bridge.local_launch_preparation.prepare",
        AsyncMock(return_value=SimpleNamespace(resolve=lambda *_a, **_k: None)),
    )
    return created_natives


def _seed_session(
    tmp_path: Path,
    tmp_db: Database,
    *,
    session_id: str,
    native_id: str,
    worktree_id: str | None,
    cwd: Path | None = None,
    status: SessionStatus = SessionStatus.IDLE,
) -> tuple[SessionManager, Any]:
    target_dir = cwd or tmp_path
    target_dir.mkdir(parents=True, exist_ok=True)
    target = SpawnTarget(
        type="local", cwd=str(target_dir), project="example", worktree_id=worktree_id,
        explicit_cwd=worktree_id is None,
    )
    tmp_db.create_session(
        session_id, "seeded", "example", str(target_dir), "local", status.value, time.time(),
        target_json=target.to_json(),
    )
    tmp_db.update_session_acp_id(session_id, native_id)
    manager = SessionManager(tmp_db)
    session = manager.get_session(session_id, exact=True)
    assert session is not None
    session.status = status
    return manager, session


def test_health_advertises_guarded_placement_admission(tmp_db: Database) -> None:
    app = FastAPI()
    app.state.session_manager = SessionManager(tmp_db)
    app.include_router(health_routes.router)
    with TestClient(app) as api:
        response = api.get("/health")
    assert response.status_code == 200
    assert response.json()["capabilities"][CAPABILITY] == 1


def test_head_guard_recognizes_native_acp_id_and_live_cli_sessions(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _session = _seed_session(
        tmp_path, tmp_db,
        session_id="managed-1", native_id="native-uuid-1", worktree_id="wt-1",
        status=SessionStatus.STOPPED,
    )
    # 1. Ground-layer head naming the stopped managed session's native UUID blocks create.
    monkeypatch.setattr(
        worktree_head, "resolve_head",
        lambda _wid: HeadInfo(
            active=True, occupied=True, head_session="native-uuid-1", state="active", tracked=True,
        ),
    )
    with pytest.raises(HTTPException) as native_blocked:
        sessions_route._enforce_worktree_head_guard("wt-1", manager)
    assert native_blocked.value.status_code == 409
    assert native_blocked.value.detail["reason"] == "worktree_head_active"

    # 2. Ground-layer head naming a fresh live CLI session blocks create.
    tmp_db.register_live_session(
        session_id="live-cli-uuid",
        machine="box",
        worktree_id="wt-2",
        repo="example",
        branch="worktree/wt-2",
        cwd=str(tmp_path),
        pid=9999,
        role="worker",
        now=time.time(),
    )
    monkeypatch.setattr(
        worktree_head, "resolve_head",
        lambda _wid: HeadInfo(
            active=True, occupied=True, head_session="live-cli-uuid", state="active", tracked=True,
        ),
    )
    with pytest.raises(HTTPException) as live_blocked:
        sessions_route._enforce_worktree_head_guard("wt-2", manager)
    assert live_blocked.value.status_code == 409
    assert live_blocked.value.detail["reason"] == "worktree_head_active"

    # 3. Unknown orphaned ghost head still fails open.
    monkeypatch.setattr(
        worktree_head, "resolve_head",
        lambda _wid: HeadInfo(
            active=True, occupied=True, head_session="ghost-unknown", state="active", tracked=True,
        ),
    )
    assert sessions_route._enforce_worktree_head_guard("wt-3", manager) is None


def test_atomic_placement_admission_survives_stop_failure_restart_and_releases_on_end(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-first", "native-after-end"])
    history_dir = tmp_path / "session-state" / "native-first"
    history_dir.mkdir(parents=True, exist_ok=True)
    history_file = history_dir / "events.jsonl"
    history_file.write_text('{"turn":1}\n', encoding="utf-8")

    target = SpawnTarget(
        type="local", cwd=str(tmp_path), project="example", worktree_id="wt-phase4",
        explicit_cwd=True,
    )

    async def exercise() -> None:
        manager = SessionManager(tmp_db)
        # 1. Concurrent create into the same worktree admits at most one bridge.
        outcomes = await asyncio.gather(
            manager.start_session(target, agent_name="example"),
            manager.start_session(target, agent_name="example"),
            return_exceptions=True,
        )
        created = [o for o in outcomes if not isinstance(o, BaseException)]
        errors = [o for o in outcomes if isinstance(o, BaseException)]
        assert len(created) == 1
        assert len(errors) == 1
        assert isinstance(errors[0], PlacementAdmissionError)
        assert errors[0].code == "placement_assigned"
        first = created[0]

        # 2. Stop preserves assignment: second create is still refused.
        await manager.stop_session(first.session_id)
        assert first.status == SessionStatus.STOPPED
        with pytest.raises(PlacementAdmissionError) as after_stop:
            await manager.start_session(target, agent_name="example")
        assert after_stop.value.code == "placement_assigned"

        # 3. Failed / unknown launch preserves assignment.
        first.status = SessionStatus.FAILED
        tmp_db.update_session_status(first.session_id, "failed", time.time())
        with pytest.raises(PlacementAdmissionError) as after_fail:
            await manager.start_session(target, agent_name="example")
        assert after_fail.value.code == "placement_assigned"

        # 4. Daemon restart (new SessionManager on same SQLite DB) preserves assignment.
        restarted = SessionManager(tmp_db)
        with pytest.raises(PlacementAdmissionError) as after_restart:
            await restarted.start_session(target, agent_name="example")
        assert after_restart.value.code == "placement_assigned"

        # 5. Explicit exact end releases assignment WITHOUT deleting native history.
        ended = await exact_end.end_exact(restarted, first.session_id, "native-first")
        assert ended.status == "ended"
        assert ended.assignment_released is True
        assert history_file.read_text(encoding="utf-8") == '{"turn":1}\n'

        # 6. After explicit end, creating a new session into the worktree succeeds.
        second = await restarted.start_session(target, agent_name="example")
        assert second.session_id != first.session_id
        assert second.acp_session_id == "native-after-end"

    asyncio.run(exercise())


def test_anchor_policy_defaults_to_worktrees_and_enforces_break_glass_eligibility_and_custody(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchor_dir = tmp_path / "example-anchor"
    anchor_dir.mkdir()
    other_dir = tmp_path / "wrong-dir"
    other_dir.mkdir()
    cfg = SimpleNamespace(
        name="example", project="example", type="local", cwd=str(anchor_dir),
        supports_worktrees=True,
    )
    resolver = SimpleNamespace(agents={"example": cfg})
    manager = SessionManager(tmp_db)
    monkeypatch.setattr(
        worktree_head, "resolve_head",
        lambda _wid: HeadInfo(active=False, occupied=False, tracked=True),
    )

    # 1. Default creation (no --target-dir, no --anchor) allows normal managed worktree allocation.
    default_target = SpawnTarget(type="local", cwd=str(anchor_dir), project="example")
    allow_add, anchor_path = enforce_anchor_policy(
        StartSessionRequest(agent="example"), default_target, resolver, manager,
    )
    assert allow_add is False
    assert anchor_path is None
    assert default_target.explicit_cwd is False

    # 2. Direct anchor creation via --target-dir without --anchor/--break-glass is refused.
    direct_no_bg = SpawnTarget(
        type="local", cwd=str(anchor_dir), project="example", explicit_cwd=True,
    )
    with pytest.raises(PlacementAdmissionError) as refused_direct:
        enforce_anchor_policy(
            StartSessionRequest(agent="example", target_dir=str(anchor_dir)),
            direct_no_bg, resolver, manager,
        )
    assert refused_direct.value.code == "anchor_direct_requires_break_glass"

    # 3. Explicit --anchor --break-glass direct-anchor succeeds on empty eligible anchor.
    direct_req = StartSessionRequest(
        agent="example", anchor_direct=True, anchor_break_glass="direct-anchor",
    )
    direct_target = SpawnTarget(type="local", cwd=str(anchor_dir), project="example")
    allow_add, anchor_path = enforce_anchor_policy(direct_req, direct_target, resolver, manager)
    assert allow_add is False
    assert anchor_path is not None
    assert direct_target.explicit_cwd is True

    # 4. Ineligible requests refused before effects: remote, missing dir, non-anchor wt, wrong dir.
    with pytest.raises(PlacementAdmissionError) as remote_refused:
        enforce_anchor_policy(
            direct_req, SpawnTarget(type="ssh", cwd="/remote", host="box"), resolver, manager,
        )
    assert remote_refused.value.code == "anchor_eligibility_refused"

    with pytest.raises(PlacementAdmissionError) as non_anchor_wt:
        enforce_anchor_policy(
            direct_req,
            SpawnTarget(type="local", cwd=str(anchor_dir), project="example", worktree_id="wt-123"),
            resolver, manager,
        )
    assert non_anchor_wt.value.code == "anchor_eligibility_refused"

    with pytest.raises(PlacementAdmissionError) as wrong_dir_refused:
        enforce_anchor_policy(
            StartSessionRequest(
                agent="example", target_dir=str(other_dir),
                anchor_direct=True, anchor_break_glass="direct-anchor",
            ),
            SpawnTarget(type="local", cwd=str(other_dir), project="example", explicit_cwd=True),
            resolver, manager,
        )
    assert wrong_dir_refused.value.code == "anchor_eligibility_refused"

    # 5. Pending legacy handoff on anchor blocks even break-glass.
    monkeypatch.setattr(
        worktree_head, "resolve_head",
        lambda _wid: HeadInfo(active=False, occupied=True, tracked=True),
    )
    with pytest.raises(PlacementAdmissionError) as pending_refused:
        enforce_anchor_policy(
            StartSessionRequest(
                agent="example", anchor_direct=True, anchor_break_glass="additional-anchor",
            ),
            SpawnTarget(type="local", cwd=str(anchor_dir), project="example"),
            resolver, manager,
        )
    assert pending_refused.value.code == "worktree_head_pending"
    monkeypatch.setattr(
        worktree_head, "resolve_head",
        lambda _wid: HeadInfo(active=False, occupied=False, tracked=True),
    )

    # 6. Once anchor has an assigned bridge: direct-anchor refuses; additional-anchor succeeds.
    manager, existing = _seed_session(
        tmp_path, tmp_db,
        session_id="anchor-1", native_id="native-anchor-1",
        worktree_id="example@anchor", cwd=anchor_dir, status=SessionStatus.STOPPED,
    )
    with pytest.raises(PlacementAdmissionError) as second_direct:
        enforce_anchor_policy(
            direct_req,
            SpawnTarget(type="local", cwd=str(anchor_dir), project="example"),
            resolver, manager,
        )
    assert second_direct.value.code == "anchor_additional_requires_break_glass"

    add_req = StartSessionRequest(
        agent="example", anchor_direct=True, anchor_break_glass="additional-anchor",
    )
    allow_add, anchor_path = enforce_anchor_policy(
        add_req, SpawnTarget(type="local", cwd=str(anchor_dir), project="example"),
        resolver, manager,
    )
    assert allow_add is True
    assert anchor_path is not None

    # 7. Retained custody on an existing anchor session blocks even additional-anchor break-glass.
    owner = RuntimeInstallation(
        "installation-a", "source-a", str(tmp_db.db_path.parent), str(tmp_db.db_path.absolute()),
    )
    epoch = tmp_db.initialize_runtime_epoch(owner)
    admission = tmp_db.enroll_runtime_producer(
        owner, epoch.epoch, RuntimeProducer("frontend-a", 101, "native-birth-a"),
    )
    tmp_db.execute_write(
        "INSERT INTO turns(session_id,turn_index,prompt,runtime_custody_json) VALUES (?,?,?,?)",
        (existing.session_id, 0, "held", admission.document()),
    )
    with pytest.raises(PlacementAdmissionError) as custody_blocked:
        enforce_anchor_policy(
            add_req, SpawnTarget(type="local", cwd=str(anchor_dir), project="example"),
            resolver, manager,
        )
    assert custody_blocked.value.code == "anchor_custody_held"


def test_client_anchor_break_glass_negotiates_capability_and_cli_validates_flags() -> None:
    # Older daemon lacking guarded_placement_admission refuses with 426 before POST.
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
        raise AssertionError(f"unexpected POST without capability: {method} {path}")

    client._request = request  # type: ignore[method-assign]
    with pytest.raises(BridgeClientError) as refused:
        client.start_session(
            agent="example", anchor_direct=True, anchor_break_glass="direct-anchor",
        )
    assert refused.value.status == 426
    assert calls == [("GET", "/health")]

    # CLI rejects invalid --anchor / --break-glass combinations with exit code 2.
    for bad_argv in (
        ["create", "example", "--anchor"],
        ["create", "example", "--break-glass", "direct-anchor"],
        ["create", "example", "--anchor", "--break-glass", "direct-anchor", "--cli"],
        ["create", "example", "--anchor", "--break-glass", "direct-anchor", "--creation-key", "k1"],
    ):
        with pytest.raises(SystemExit) as rejected:
            cli.main(bad_argv)
        assert rejected.value.code == 2


def test_isolated_full_create_list_send_read_stop_resume_end_lifecycle(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Qualify full create -> list -> send -> read -> stop -> resume -> end in isolation."""
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-lifecycle-1", "native-lifecycle-2"])
    wt_dir = tmp_path / "wt-isolated"
    wt_dir.mkdir()
    history_file = tmp_path / "session-state" / "native-lifecycle-1" / "events.jsonl"
    history_file.parent.mkdir(parents=True, exist_ok=True)
    history_file.write_text('{"event":"user.message","text":"hello"}\n', encoding="utf-8")

    monkeypatch.setattr(
        worktree_head, "resolve_head",
        lambda _wid: HeadInfo(active=False, occupied=False, tracked=True),
    )

    class _FakeResolver:
        agents = {
            "example": SimpleNamespace(
                name="example", project="example", type="local",
                cwd=str(tmp_path / "anchor"), supports_worktrees=True,
            ),
        }

        async def resolve_async(self, agent_name: str, **_kw: Any) -> SpawnTarget:
            return SpawnTarget(
                type="local", cwd=str(wt_dir), project="example",
                worktree_id="wt-isolated", explicit_cwd=True,
            )

    manager = SessionManager(tmp_db)
    app = FastAPI()
    app.state.session_manager = manager
    app.state.resolver = _FakeResolver()
    app.state.ready = True
    app.include_router(sessions_route.router)
    app.include_router(exact_end.router)

    with TestClient(app) as api:
        # 1. Create new session in isolated worktree.
        created = api.post(
            "/api/v1/sessions",
            json={"agent": "example", "worktree_id": "wt-isolated", "force_new": True},
        )
        assert created.status_code == 201
        sid = created.json()["session_id"]

        # 2. List shows the created session with its exact native identity.
        listed = api.get("/api/v1/sessions")
        assert listed.status_code == 200
        rows = [r for r in listed.json()["sessions"] if r["session_id"] == sid]
        assert len(rows) == 1
        assert rows[0]["acp_session_id"] == "native-lifecycle-1"

        # 3. Record turn/event (send + read) and verify events are readable.
        session = manager.get_session(sid, exact=True)
        assert session is not None and session.event_log is not None
        session.turn_count = 1
        session.event_log.append("agent_message", {"text": "isolated reply"})
        assert any(e.event == "agent_message" for e in session.event_log.get_events(0))

        # 4. Stop preserves assignment -> second create into same worktree refused 409.
        stopped = api.post(f"/api/v1/sessions/{sid}/stop")
        assert stopped.status_code == 204
        blocked_after_stop = api.post(
            "/api/v1/sessions",
            json={"agent": "example", "worktree_id": "wt-isolated", "force_new": True},
        )
        assert blocked_after_stop.status_code == 409
        assert blocked_after_stop.json()["detail"]["code"] == "placement_assigned"

        # 5. Resume restores the exact original session and native identity.
        resumed = api.post(f"/api/v1/sessions/{sid}/resume")
        assert resumed.status_code == 200
        assert resumed.json()["session_id"] == sid
        assert resumed.json()["acp_session_id"] == "native-lifecycle-1"

        # 6. Explicit exact end releases assignment while preserving native history on disk.
        ended = api.post(
            f"/api/v1/sessions/{sid}/end/exact",
            json={"native_session_id": "native-lifecycle-1"},
        )
        assert ended.status_code == 200
        assert ended.json()["assignment_released"] is True
        assert ended.json()["history_preserved"] is True
        assert history_file.read_text(encoding="utf-8") == '{"event":"user.message","text":"hello"}\n'

        # 7. After explicit end, creating a fresh session in the worktree succeeds.
        recreated = api.post(
            "/api/v1/sessions",
            json={"agent": "example", "worktree_id": "wt-isolated", "force_new": True},
        )
        assert recreated.status_code == 201
        assert recreated.json()["session_id"] != sid

