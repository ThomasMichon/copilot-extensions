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
    local_machine_key,
    norm_path,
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
    prepare_cwd_resolver: Any | None = None,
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
    async def _fake_prepare(target: SpawnTarget, session_id: str) -> Any:
        resolved = (
            prepare_cwd_resolver(target, session_id)
            if callable(prepare_cwd_resolver)
            else None
        )
        return SimpleNamespace(
            cwd=resolved,
            resolve=lambda *_a, **_k: ([], resolved, {}) if resolved is not None else None,
        )

    monkeypatch.setattr("agent_bridge.local_launch_preparation.prepare", _fake_prepare)
    monkeypatch.setattr("agent_bridge.session_lifecycle._cleanup_worktree", AsyncMock())
    monkeypatch.setattr("agent_bridge.session_manager._cleanup_worktree", AsyncMock())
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
    assert isinstance(native_blocked.value.detail, dict)
    assert native_blocked.value.detail["reason"] == "worktree_head_active"

    # 2. Ground-layer head naming a fresh live CLI session blocks create.
    tmp_db.register_live_session(
        session_id="live-cli-uuid",
        machine=local_machine_key(),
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
    assert isinstance(live_blocked.value.detail, dict)
    assert live_blocked.value.detail["reason"] == "worktree_head_active"

    # 3. Unknown orphaned ghost head still fails open.
    monkeypatch.setattr(
        worktree_head, "resolve_head",
        lambda _wid: HeadInfo(
            active=True, occupied=True, head_session="ghost-unknown", state="active", tracked=True,
        ),
    )
    sessions_route._enforce_worktree_head_guard("wt-3", manager)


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


def test_starting_managed_session_and_live_cli_registration_mutually_exclude_across_connections(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Both commit orders between STARTING managed create and live CLI register are mutually exclusive."""
    other_conn = Database(tmp_db.db_path)
    try:
        dir_a = tmp_path / "order-a"
        dir_b = tmp_path / "order-b"
        dir_a.mkdir()
        dir_b.mkdir()
        # Order A: managed STARTING insert reserves ownership -> CLI registration on separate DB returns 'reserved'.
        target_a = SpawnTarget(
            type="local", cwd=str(dir_a), project="example", worktree_id="wt-order-a",
            explicit_cwd=True,
        )
        tmp_db.create_session(
            "managed-starting-a", "a", "example", str(dir_a), "local", "starting", time.time(),
            target_json=target_a.to_json(),
            placement_worktree_id="wt-order-a",
        )
        cli_status = other_conn.register_live_session(
            session_id="cli-a",
            machine=local_machine_key(),
            worktree_id="wt-order-a",
            repo="example",
            branch="worktree/wt-order-a",
            cwd=str(dir_a),
            pid=1111,
            role="worker",
            now=time.time(),
        )
        assert cli_status == "reserved"

        # Order B: CLI live registration commits first -> managed STARTING insert on separate DB raises placement_assigned.
        target_b = SpawnTarget(
            type="local", cwd=str(dir_b), project="example", worktree_id="wt-order-b",
            explicit_cwd=True,
        )
        cli_b = other_conn.register_live_session(
            session_id="cli-b",
            machine=local_machine_key(),
            worktree_id="wt-order-b",
            repo="example",
            branch="worktree/wt-order-b",
            cwd=str(dir_b),
            pid=2222,
            role="worker",
            now=time.time(),
        )
        assert cli_b == "live"
        with pytest.raises(PlacementAdmissionError) as blocked:
            tmp_db.create_session(
                "managed-starting-b", "b", "example", str(dir_b), "local", "starting",
                time.time(),
                target_json=target_b.to_json(),
                placement_worktree_id="wt-order-b",
            )
        assert blocked.value.code == "placement_assigned"
    finally:
        other_conn.close()


def test_target_dir_only_create_cannot_bypass_existing_worktree_assignment(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-wt-dir"])
    wt_dir = tmp_path / "wt-existing"
    wt_dir.mkdir()
    manager, _existing = _seed_session(
        tmp_path, tmp_db,
        session_id="managed-wt", native_id="native-wt", worktree_id="wt-existing",
        cwd=wt_dir, status=SessionStatus.STOPPED,
    )
    dir_only_target = SpawnTarget(
        type="local", cwd=str(wt_dir), project="example", worktree_id=None, explicit_cwd=True,
    )

    async def exercise() -> None:
        with pytest.raises(PlacementAdmissionError) as refused:
            await manager.start_session(dir_only_target, agent_name="example")
        assert refused.value.code == "placement_assigned"
        assert refused.value.extra.get("worktree_id") == "wt-existing"

    asyncio.run(exercise())


def test_direct_anchor_with_ordinary_worktree_id_or_agentless_post_requires_break_glass(
    tmp_path: Path, tmp_db: Database,
) -> None:
    anchor_dir = tmp_path / "anchor-repo"
    anchor_dir.mkdir()
    cfg = SimpleNamespace(
        name="example", project="example", type="local", cwd=str(anchor_dir),
        supports_worktrees=True,
    )
    resolver = SimpleNamespace(agents={"example": cfg})
    manager = SessionManager(tmp_db)

    # 1. Agent-less POST targeting the registered anchor (project=None -> uses_worktree_owner=False).
    agentless_target = SpawnTarget(type="local", cwd=str(anchor_dir))
    with pytest.raises(PlacementAdmissionError) as agentless_refused:
        enforce_anchor_policy(
            StartSessionRequest(target_dir=str(anchor_dir)), agentless_target, resolver, manager,
        )
    assert agentless_refused.value.code == "anchor_direct_requires_break_glass"

    # 2. Ordinary worktree_id with explicit_cwd pointing at the registered anchor.
    ordinary_wt_target = SpawnTarget(
        type="local", cwd=str(anchor_dir), project="example", worktree_id="wt-spoof",
        explicit_cwd=True,
    )
    with pytest.raises(PlacementAdmissionError) as wt_refused:
        enforce_anchor_policy(
            StartSessionRequest(agent="example", worktree_id="wt-spoof", target_dir=str(anchor_dir)),
            ordinary_wt_target, resolver, manager, agent_name="example",
        )
    assert wt_refused.value.code == "anchor_direct_requires_break_glass"


def test_core_v2_routes_guarded_local_worktree_and_anchor_starts_to_legacy_owner() -> None:
    from agent_bridge.core_v2.transport_builder import supports_core_v2_target

    assert supports_core_v2_target(
        SpawnTarget(type="local", cwd="/ws", worktree_id="wt-1"),
        extra_kwargs={"placement_guarded": True},
        platform="linux",
    ) is False
    assert supports_core_v2_target(
        SpawnTarget(type="local", cwd="/ws", explicit_cwd=True),
        extra_kwargs={"placement_guarded": True},
        platform="linux",
    ) is False
    assert supports_core_v2_target(
        SpawnTarget(type="local", cwd="/ws"),
        extra_kwargs={"placement_anchor_dir": "/ws"},
        platform="linux",
    ) is False
    assert supports_core_v2_target(
        SpawnTarget(type="local", cwd="/ws"),
        extra_kwargs={"allow_additional_anchor": True},
        platform="linux",
    ) is False


def test_additional_anchor_with_canonical_anchor_key_bypasses_active_head_not_pending(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-anchor-2"])
    anchor_dir = tmp_path / "example-anchor"
    anchor_dir.mkdir()
    manager, _existing = _seed_session(
        tmp_path, tmp_db,
        session_id="anchor-1", native_id="native-anchor-1",
        worktree_id="example@anchor", cwd=anchor_dir, status=SessionStatus.IDLE,
    )
    cfg = SimpleNamespace(
        name="example", project="example", type="local", cwd=str(anchor_dir),
        supports_worktrees=True,
    )

    class _AnchorResolver:
        agents = {"example": cfg}

        async def resolve_async(self, agent_name: str, **_kw: Any) -> SpawnTarget:
            return SpawnTarget(type="local", cwd=str(anchor_dir), project="example")

    app = FastAPI()
    app.state.session_manager = manager
    app.state.resolver = _AnchorResolver()
    app.state.ready = True
    app.include_router(sessions_route.router)

    # 1. Active anchor head with canonical example@anchor + additional-anchor succeeds.
    monkeypatch.setattr(
        worktree_head, "resolve_head",
        lambda _wid: HeadInfo(
            active=True, occupied=True, head_session="native-anchor-1", state="active", tracked=True,
        ),
    )
    with TestClient(app) as api:
        ok = api.post(
            "/api/v1/sessions",
            json={
                "agent": "example",
                "worktree_id": "example@anchor",
                "anchor_direct": True,
                "anchor_break_glass": "additional-anchor",
                "force_new": True,
            },
        )
        assert ok.status_code == 201

        # 2. Pending handoff on example@anchor still refuses even with additional-anchor.
        monkeypatch.setattr(
            worktree_head, "resolve_head",
            lambda _wid: HeadInfo(active=False, occupied=True, tracked=True),
        )
        pending = api.post(
            "/api/v1/sessions",
            json={
                "agent": "example",
                "worktree_id": "example@anchor",
                "anchor_direct": True,
                "anchor_break_glass": "additional-anchor",
                "force_new": True,
            },
        )
        assert pending.status_code == 409
        assert pending.json()["detail"]["reason"] == "worktree_head_pending"


def test_remote_acp_rejects_anchor_break_glass_options_before_effects(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.remote_acp_sessions import has_local_launch_options

    req = StartSessionRequest(
        agent="remote-acp:peer",
        anchor_direct=True,
        anchor_break_glass="direct-anchor",
    )
    assert has_local_launch_options(req) is True

    connect_called = AsyncMock(side_effect=AssertionError("remote ACP session must not open"))
    monkeypatch.setattr("agent_bridge.remote_acp_sessions.connect_remote_session", connect_called)
    manager = SessionManager(tmp_db)
    app = FastAPI()
    app.state.session_manager = manager
    app.state.resolver = SimpleNamespace(
        agents={},
        remote_acp_catalog=SimpleNamespace(targets={"peer": object()}),
    )
    app.state.ready = True
    app.include_router(sessions_route.router)

    with TestClient(app) as api:
        resp = api.post(
            "/api/v1/sessions",
            json={
                "agent": "remote-acp:peer",
                "anchor_direct": True,
                "anchor_break_glass": "direct-anchor",
            },
        )
    assert resp.status_code == 422
    connect_called.assert_not_awaited()
    assert manager.list_sessions() == []


def test_cli_create_with_anchor_break_glass_does_not_hit_singleton_pre_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import resume_handoff_cli

    called_reject: list[bool] = []
    monkeypatch.setattr(
        resume_handoff_cli, "reject_singleton_create",
        lambda **_kw: called_reject.append(True),
    )
    forwarded: list[dict[str, Any]] = []

    class _FakeClient:
        def get_session(self, _t: str) -> None:
            return None

        def get_session_by_id(self, _t: str) -> None:
            return None

    def _record_target(_c: Any, _t: str, **kw: Any) -> str:
        forwarded.append(kw)
        return "sid-anchor"

    monkeypatch.setattr(cli, "_get_client", lambda **_kw: _FakeClient())
    monkeypatch.setattr(cli, "_caller_id_for", lambda _a: None)
    monkeypatch.setattr(cli, "_resolve_target", _record_target)
    monkeypatch.setattr(cli, "_connection_identity", lambda _c, _s: {"session_id": "sid-anchor"})
    monkeypatch.setattr(cli, "_print_connection_identity", lambda _i: None)
    cli.main(["create", "singleton-repo", "--anchor", "--break-glass", "direct-anchor"])
    assert called_reject == []
    assert forwarded and forwarded[0]["anchor_direct"] is True
    assert forwarded[0]["anchor_break_glass"] == "direct-anchor"


def test_id_only_heartbeat_cannot_revive_stale_cli_in_starting_managed_worktree(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """An ID-only heartbeat (worktree_id=None) must not revive an expired CLI row while managed is STARTING."""
    other_conn = Database(tmp_db.db_path)
    try:
        stale_ts = time.time() - 3600.0
        assert other_conn.register_live_session(
            session_id="cli-stale",
            machine=local_machine_key(),
            worktree_id="wt-revive",
            repo="example",
            branch="worktree/wt-revive",
            cwd=str(tmp_path),
            pid=3333,
            role="worker",
            now=stale_ts,
        ) == "live"
        target = SpawnTarget(
            type="local", cwd=str(tmp_path), project="example", worktree_id="wt-revive",
            explicit_cwd=True,
        )
        tmp_db.create_session(
            "managed-starting-revive", "r", "example", str(tmp_path), "local", "starting",
            time.time(),
            target_json=target.to_json(),
            placement_worktree_id="wt-revive",
        )
        # ID-only heartbeat omits worktree_id; managed STARTING fences stale CLI (taken-over / reserved).
        revived = other_conn.register_live_session(
            session_id="cli-stale",
            machine=None,
            worktree_id=None,
            repo=None,
            branch=None,
            cwd=None,
            pid=3333,
            role=None,
            now=time.time(),
        )
        assert revived in {"reserved", "taken-over"}
    finally:
        other_conn.close()


def test_directory_only_and_conflicting_worktree_selectors_and_agentless_post_blocked(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Directory-only creates persist assignment; conflicting ID/dir and agent-less POSTs are blocked."""
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-dir-first", "native-after-end"])
    wt_a = tmp_path / "wt-dir-a"
    wt_a.mkdir()
    monkeypatch.setattr(
        worktree_head, "resolve_head",
        lambda _wid: HeadInfo(active=False, occupied=False, tracked=True),
    )

    manager = SessionManager(tmp_db)
    app = FastAPI()
    app.state.session_manager = manager
    app.state.resolver = SimpleNamespace(agents={})
    app.state.ready = True
    app.include_router(sessions_route.router)

    with TestClient(app) as api:
        # 1. Agent-less POST with only target_dir marks explicit_cwd=True and creates first session.
        first = api.post("/api/v1/sessions", json={"target_dir": str(wt_a)})
        assert first.status_code == 201
        first_id = first.json()["session_id"]
        first_sess = manager.get_session(first_id, exact=True)
        assert first_sess is not None and first_sess.target.explicit_cwd is True

        # 2. Stop first session; second agent-less POST to same target_dir is refused (409).
        assert api.post(f"/api/v1/sessions/{first_id}/stop").status_code == 204
        second_dir_only = api.post("/api/v1/sessions", json={"target_dir": str(wt_a)})
        assert second_dir_only.status_code == 409
        assert second_dir_only.json()["detail"]["code"] == "placement_assigned"

        # 3. Conflicting selector (--target-dir wt_a + free --worktree-id wt-other) is ALSO refused!
        conflicting = api.post(
            "/api/v1/sessions",
            json={"target_dir": str(wt_a), "worktree_id": "wt-other"},
        )
        assert conflicting.status_code == 409
        assert conflicting.json()["detail"]["code"] == "placement_assigned"

        # 4. Explicit end releases assignment -> fresh create at wt_a now succeeds.
        assert api.delete(f"/api/v1/sessions/{first_id}").status_code == 204
        recreated = api.post("/api/v1/sessions", json={"target_dir": str(wt_a)})
        assert recreated.status_code == 201
        assert recreated.json()["session_id"] != first_id


def test_directory_only_managed_start_and_cli_registration_mutually_exclude_both_orders(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Directory-only STARTING managed launch and local CLI registration mutually exclude in both orders."""
    dir_a = tmp_path / "dir-order-a"
    dir_b = tmp_path / "dir-order-b"
    dir_a.mkdir()
    dir_b.mkdir()
    local_host = local_machine_key()
    other_conn = Database(tmp_db.db_path)
    try:
        # Order A: directory-only managed STARTING commits first -> CLI registration for dir_a returns 'reserved'.
        target_a = SpawnTarget(type="local", cwd=str(dir_a), explicit_cwd=True)
        tmp_db.create_session(
            "dir-managed-a", "da", None, str(dir_a), "local", "starting", time.time(),
            target_json=target_a.to_json(),
            placement_explicit_dir=norm_path(str(dir_a)),
        )
        cli_a = other_conn.register_live_session(
            session_id="cli-dir-a",
            machine=local_host,
            worktree_id=None,
            repo="example",
            branch="main",
            cwd=str(dir_a),
            pid=4444,
            role="worker",
            now=time.time(),
        )
        assert cli_a == "reserved"

        # Order B: CLI registration commits first for dir_b -> directory-only managed STARTING raises placement_assigned.
        cli_b = other_conn.register_live_session(
            session_id="cli-dir-b",
            machine=local_host,
            worktree_id=None,
            repo="example",
            branch="main",
            cwd=str(dir_b),
            pid=5555,
            role="worker",
            now=time.time(),
        )
        assert cli_b == "live"
        target_b = SpawnTarget(type="local", cwd=str(dir_b), explicit_cwd=True)
        with pytest.raises(PlacementAdmissionError) as blocked:
            tmp_db.create_session(
                "dir-managed-b", "db", None, str(dir_b), "local", "starting", time.time(),
                target_json=target_b.to_json(),
                placement_explicit_dir=norm_path(str(dir_b)),
            )
        assert blocked.value.code == "placement_assigned"
    finally:
        other_conn.close()


def test_mismatched_anchor_key_rejected_before_head_check(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Agent A with worktree_id=B@anchor must be rejected instead of checking B's head for A's CWD."""
    dir_a = tmp_path / "repo-a"
    dir_b = tmp_path / "repo-b"
    dir_a.mkdir()
    dir_b.mkdir()
    resolver = SimpleNamespace(agents={
        "repo-a": SimpleNamespace(
            name="repo-a", project="repo-a", type="local", cwd=str(dir_a), supports_worktrees=True,
        ),
        "repo-b": SimpleNamespace(
            name="repo-b", project="repo-b", type="local", cwd=str(dir_b), supports_worktrees=True,
        ),
    })
    manager = SessionManager(tmp_db)
    target = SpawnTarget(type="local", cwd=str(dir_a), project="repo-a", worktree_id="repo-b@anchor")
    with pytest.raises(PlacementAdmissionError) as refused:
        enforce_anchor_policy(
            StartSessionRequest(
                agent="repo-a",
                worktree_id="repo-b@anchor",
                anchor_direct=True,
                anchor_break_glass="additional-anchor",
            ),
            target, resolver, manager, agent_name="repo-a",
        )
    assert refused.value.code == "anchor_eligibility_refused"


def test_remote_machine_live_session_at_identical_path_does_not_block_local_create(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh CLI registration on a different machine at the same path must not block local creation."""
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-local-ok"])
    shared_path = tmp_path / "same-path"
    shared_path.mkdir()
    tmp_db.register_live_session(
        session_id="remote-cli-1",
        machine="other-remote-machine",
        worktree_id="wt-same",
        repo="example",
        branch="worktree/wt-same",
        cwd=str(shared_path),
        pid=6666,
        role="worker",
        now=time.time(),
    )
    manager = SessionManager(tmp_db)
    local_target = SpawnTarget(
        type="local", cwd=str(shared_path), project="example",
        worktree_id="wt-same", explicit_cwd=True,
    )

    async def exercise() -> None:
        session = await manager.start_session(local_target, agent_name="example")
        assert session.acp_session_id == "native-local-ok"

    asyncio.run(exercise())


def test_existing_direct_anchor_session_does_not_block_unassigned_worktree_preflight(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """create repo --worktree-id free-wt (explicit_cwd=False, initial cwd=anchor) succeeds with active anchor."""
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-free-wt"])
    anchor_dir = tmp_path / "repo-anchor"
    anchor_dir.mkdir()
    manager, _anchor_sess = _seed_session(
        tmp_path, tmp_db,
        session_id="anchor-owner", native_id="native-anchor",
        worktree_id="example@anchor", cwd=anchor_dir, status=SessionStatus.IDLE,
    )
    # Initial target before prepare() still holds anchor_dir with explicit_cwd=False.
    free_wt_target = SpawnTarget(
        type="local", cwd=str(anchor_dir), project="example",
        worktree_id="free-wt", explicit_cwd=False,
    )

    async def exercise() -> None:
        session = await manager.start_session(free_wt_target, agent_name="example")
        assert session.acp_session_id == "native-free-wt"

    asyncio.run(exercise())


def test_transactional_placement_check_performs_no_realpath_syscalls_under_write_lock(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inside BEGIN IMMEDIATE, assert_placement_free_in_tx uses DB-only lexical comparisons (no realpath)."""
    wt_dir = tmp_path / "no-realpath-dir"
    wt_dir.mkdir()
    key = norm_path(str(wt_dir))
    assert key is not None
    def _forbid_norm_path(_raw: str | None) -> str | None:
        raise AssertionError("norm_path called inside transaction")

    monkeypatch.setattr("agent_bridge.placement_admission.norm_path", _forbid_norm_path)
    from agent_bridge.placement_admission import assert_placement_free_in_tx

    with tmp_db._write_lock:
        conn = tmp_db._get_conn()
        assert_placement_free_in_tx(
            conn,
            worktree_id="wt-db-only",
            explicit_dir=key,
            explicit_dir_keys=frozenset({key}),
            local_machine=local_machine_key(),
        )


def test_logical_execution_space_machine_key_distinct_from_hostname(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Logical execution-space key (distinct from physical hostname) is treated as local, with legacy fallback."""
    monkeypatch.setattr("agent_bridge.placement_admission.socket.gethostname", lambda: "physical-host")
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-wsl-ok", "native-dir-starting"])
    wt_logical = tmp_path / "wt-logical"
    wt_legacy = tmp_path / "wt-legacy"
    wt_other_space = tmp_path / "wt-other-space"
    wt_dir_guard = tmp_path / "wt-dir-guard"
    for d in (wt_logical, wt_legacy, wt_other_space, wt_dir_guard):
        d.mkdir()

    resolver = SimpleNamespace(_local_machine=SimpleNamespace(key="logical-space-win"), agents={})
    manager = SessionManager(tmp_db)
    manager.set_resolver(resolver)

    # 1. Local CLI registered with logical key (different from physical hostname) blocks managed create.
    assert tmp_db.register_live_session(
        session_id="cli-logical",
        machine="logical-space-win",
        worktree_id="wt-logical",
        repo="example",
        branch="main",
        cwd=str(wt_logical),
        pid=7001,
        role="worker",
        now=time.time(),
    ) == "live"
    async def _try_logical() -> None:
        with pytest.raises(PlacementAdmissionError) as blocked:
            await manager.start_session(
                SpawnTarget(type="local", cwd=str(wt_logical), project="example", worktree_id="wt-logical", explicit_cwd=True),
                agent_name="example",
            )
        assert blocked.value.code == "placement_assigned"
    asyncio.run(_try_logical())

    # 2. Legacy CLI registered with physical hostname still blocks local managed create.
    assert tmp_db.register_live_session(
        session_id="cli-legacy-host",
        machine="physical-host",
        worktree_id="wt-legacy",
        repo="example",
        branch="main",
        cwd=str(wt_legacy),
        pid=7002,
        role="worker",
        now=time.time(),
    ) == "live"
    async def _try_legacy() -> None:
        with pytest.raises(PlacementAdmissionError) as blocked:
            await manager.start_session(
                SpawnTarget(type="local", cwd=str(wt_legacy), project="example", worktree_id="wt-legacy", explicit_cwd=True),
                agent_name="example",
            )
        assert blocked.value.code == "placement_assigned"
    asyncio.run(_try_legacy())

    # 3. Different execution space on same physical host (e.g. logical-space-wsl) does NOT block local create.
    assert tmp_db.register_live_session(
        session_id="cli-other-space",
        machine="logical-space-wsl",
        worktree_id="wt-other-space",
        repo="example",
        branch="main",
        cwd=str(wt_other_space),
        pid=7003,
        role="worker",
        now=time.time(),
    ) == "live"
    async def _try_other_space() -> None:
        sess = await manager.start_session(
            SpawnTarget(type="local", cwd=str(wt_other_space), project="example", worktree_id="wt-other-space", explicit_cwd=True),
            agent_name="example",
        )
        assert sess.acp_session_id == "native-wsl-ok"
    asyncio.run(_try_other_space())

    # 4. Directory-only STARTING managed session blocks CLI registration carrying logical machine key.
    dir_target = SpawnTarget(type="local", cwd=str(wt_dir_guard), explicit_cwd=True)
    tmp_db.create_session(
        "managed-dir-logical", "mdl", None, str(wt_dir_guard), "local", "starting", time.time(),
        target_json=dir_target.to_json(),
        placement_explicit_dir=norm_path(str(wt_dir_guard)),
        local_machine="logical-space-win",
    )
    cli_blocked = tmp_db.register_live_session(
        session_id="cli-dir-logical",
        machine="logical-space-win",
        worktree_id=None,
        repo="example",
        branch="main",
        cwd=str(wt_dir_guard),
        pid=7004,
        role="worker",
        now=time.time(),
    )
    assert cli_blocked == "reserved"


def test_assigned_stopped_session_survives_gc_and_daemon_restart_until_explicit_end(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stopped assigned sessions are preserved across 7-day GC + daemon restart until explicit end."""
    from agent_bridge.models import RetentionConfig

    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-gc-wt", "native-gc-dir", "native-after-end"])
    wt_dir = tmp_path / "wt-gc"
    dir_only = tmp_path / "dir-gc"
    wt_dir.mkdir()
    dir_only.mkdir()
    manager = SessionManager(tmp_db, retention=RetentionConfig(vacuum=False))

    async def setup_and_stop() -> tuple[str, str]:
        s_wt = await manager.start_session(
            SpawnTarget(type="local", cwd=str(wt_dir), project="example", worktree_id="wt-gc", explicit_cwd=True),
            agent_name="example",
        )
        s_dir = await manager.start_session(
            SpawnTarget(type="local", cwd=str(dir_only), explicit_cwd=True),
            agent_name=None,
        )
        await manager.stop_session(s_wt.session_id)
        await manager.stop_session(s_dir.session_id)
        return s_wt.session_id, s_dir.session_id

    wt_sid, dir_sid = asyncio.run(setup_and_stop())
    old_ts = time.time() - 10 * 86400
    tmp_db.execute_write("UPDATE sessions SET updated_at=? WHERE id IN (?, ?)", (old_ts, wt_sid, dir_sid))

    # GC must not prune non-ended assigned sessions.
    gc_result = manager.gc(now=time.time())
    assert wt_sid not in gc_result["pruned"]
    assert dir_sid not in gc_result["pruned"]

    # Restart daemon and verify both placements still block new creation.
    restarted = SessionManager(tmp_db, retention=RetentionConfig(vacuum=False))
    async def verify_after_restart() -> None:
        with pytest.raises(PlacementAdmissionError) as e1:
            await restarted.start_session(
                SpawnTarget(type="local", cwd=str(wt_dir), project="example", worktree_id="wt-gc", explicit_cwd=True),
                agent_name="example",
            )
        assert e1.value.code == "placement_assigned"
        with pytest.raises(PlacementAdmissionError) as e2:
            await restarted.start_session(
                SpawnTarget(type="local", cwd=str(dir_only), explicit_cwd=True),
                agent_name=None,
            )
        assert e2.value.code == "placement_assigned"

        # Explicit end releases ownership -> new creation now succeeds.
        await restarted.end_session(wt_sid)
        created = await restarted.start_session(
            SpawnTarget(type="local", cwd=str(wt_dir), project="example", worktree_id="wt-gc", explicit_cwd=True),
            agent_name="example",
        )
        assert created.acp_session_id == "native-after-end"

    asyncio.run(verify_after_restart())


def test_handoff_succession_allows_second_handoff_and_create_after_ending_successor(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-memory + persisted successor_id allows A->B->C handoff and fresh create after ending C."""
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-a", "native-b", "native-c", "native-d"])
    monkeypatch.setattr("agent_bridge.hosting_policy.require_session_hosting", AsyncMock(return_value=SimpleNamespace(changed=lambda _m: False)))
    wt_dir = tmp_path / "wt-handoff-chain"
    wt_dir.mkdir()
    manager = SessionManager(tmp_db)
    target = SpawnTarget(
        type="local", cwd=str(wt_dir), project="example", worktree_id="wt-handoff-chain", explicit_cwd=True,
    )

    async def exercise() -> None:
        sess_a = await manager.start_session(target, agent_name="example")
        sess_b = await manager.handoff_session(sess_a.session_id, seed_text="brief-1")
        assert sess_a.successor_id == sess_b.session_id

        # Second handoff B -> C must not be blocked by superseded A still in _sessions.
        sess_c = await manager.handoff_session(sess_b.session_id, seed_text="brief-2")
        assert sess_b.successor_id == sess_c.session_id

        # Explicitly ending C must allow a brand-new session D in the same worktree.
        await manager.end_session(sess_c.session_id)
        sess_d = await manager.start_session(target, agent_name="example")
        assert sess_d.acp_session_id == "native-d"

    asyncio.run(exercise())


def test_autodiscovered_projects_yaml_repo_enforces_anchor_break_glass(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Auto-discovered projects.yaml repositories resolve supports_worktrees and enforce anchor guard."""
    from agent_bridge.agent_registry import discover_local_agents

    wt_anchor = tmp_path / "wt-project"
    singleton_anchor = tmp_path / "singleton-project"
    wt_anchor.mkdir()
    singleton_anchor.mkdir()

    projects_yaml = tmp_path / "projects.yaml"
    projects_yaml.write_text(
        "projects:\n"
        "  wt-project:\n"
        f'    anchor: "{wt_anchor.as_posix()}"\n'
        "  singleton-project:\n"
        f'    anchor: "{singleton_anchor.as_posix()}"\n'
        "    base_repo: true\n",
        encoding="utf-8",
    )
    repos_yaml = tmp_path / "repos.yaml"
    repos_yaml.write_text(
        "repos:\n"
        "  wt-project:\n"
        "    class: worktree\n"
        "  singleton-project:\n"
        "    class: singleton\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(projects_yaml))
    monkeypatch.setenv("AGENT_WORKTREES_REPOS_YAML", str(repos_yaml))

    discovered = discover_local_agents()
    assert discovered["wt-project"].supports_worktrees is True
    assert discovered["singleton-project"].supports_worktrees is False

    resolver = SimpleNamespace(agents=discovered)
    manager = SessionManager(tmp_db)
    direct_target = SpawnTarget(type="local", cwd=str(wt_anchor), project="wt-project", explicit_cwd=True)
    with pytest.raises(PlacementAdmissionError) as refused:
        enforce_anchor_policy(
            StartSessionRequest(agent="wt-project", target_dir=str(wt_anchor)),
            direct_target, resolver, manager, agent_name="wt-project",
        )
    assert refused.value.code == "anchor_direct_requires_break_glass"


def test_worktree_id_create_checks_and_reserves_resolved_directory_both_orders(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--target-dir first then --worktree-id (and reverse) both enforce resolved-directory admission."""
    anchor_dir = tmp_path / "anchor-rev"
    wt_dir = tmp_path / "wt-rev-checkout"
    anchor_dir.mkdir()
    wt_dir.mkdir()

    def _resolve_cwd(target: SpawnTarget, _sid: str) -> str | None:
        if target.worktree_id == "wt-rev":
            return str(wt_dir)
        return target.cwd

    _patch_fake_local_spawn(
        monkeypatch,
        acp_ids=["native-dir-incumbent", "native-wt-owner"],
        prepare_cwd_resolver=_resolve_cwd,
    )
    manager = SessionManager(tmp_db)

    async def exercise() -> None:
        # 1. Create directory-only session at wt_dir, then stop it.
        incumbent = await manager.start_session(
            SpawnTarget(type="local", cwd=str(wt_dir), explicit_cwd=True),
            agent_name=None,
        )
        await manager.stop_session(incumbent.session_id)

        # 2. Reverse selector order: --worktree-id wt-rev (explicit_cwd=False, initial cwd=anchor_dir)
        #    resolves to wt_dir during prepare() -> transactional admission MUST refuse!
        wt_target = SpawnTarget(
            type="local", cwd=str(anchor_dir), project="example",
            worktree_id="wt-rev", explicit_cwd=False,
        )
        with pytest.raises(PlacementAdmissionError) as blocked:
            await manager.start_session(wt_target, agent_name="example")
        assert blocked.value.code == "placement_assigned"

        # 3. End incumbent -> --worktree-id wt-rev now succeeds AND reserves dir:<wt_dir>.
        await manager.end_session(incumbent.session_id)
        owner = await manager.start_session(wt_target, agent_name="example")
        assert owner.acp_session_id == "native-wt-owner"

        # 4. Subsequent --target-dir wt_dir create is blocked both while active AND after stop!
        with pytest.raises(PlacementAdmissionError) as dir_blocked:
            await manager.start_session(
                SpawnTarget(type="local", cwd=str(wt_dir), explicit_cwd=True),
                agent_name=None,
            )
        assert dir_blocked.value.code == "placement_assigned"

        await manager.stop_session(owner.session_id)
        with pytest.raises(PlacementAdmissionError) as stopped_dir_blocked:
            await manager.start_session(
                SpawnTarget(type="local", cwd=str(wt_dir), explicit_cwd=True),
                agent_name=None,
            )
        assert stopped_dir_blocked.value.code == "placement_assigned"

    asyncio.run(exercise())


def test_pre_upgrade_stopped_worktree_and_additional_anchor_survive_gc_and_restart(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-upgrade stopped worktree rows (no config_json/ownership) and additional-anchor survive GC."""
    from agent_bridge.models import RetentionConfig

    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-add-anchor"])
    wt_dir = tmp_path / "wt-pre-upgrade"
    anchor_dir = tmp_path / "anchor-add-gc"
    wt_dir.mkdir()
    anchor_dir.mkdir()
    old_ts = time.time() - 10 * 86400

    # 1. Pre-upgrade stopped worktree session: config_json=None, no worktree_ownership row.
    legacy_target = SpawnTarget(
        type="local", cwd=str(wt_dir), project="example", worktree_id="wt-pre-upgrade",
    )
    tmp_db.create_session(
        "legacy-pre-upgrade", "leg", "example", str(wt_dir), "local", "stopped", old_ts,
        target_json=legacy_target.to_json(), config_json=None,
    )
    tmp_db.update_session_acp_id("legacy-pre-upgrade", "native-legacy-wt")

    # 2. Additional-anchor session created with allow_additional_anchor=True, then stopped.
    manager = SessionManager(tmp_db, retention=RetentionConfig(vacuum=False))
    async def _create_and_stop_additional() -> str:
        sess = await manager.start_session(
            SpawnTarget(type="local", cwd=str(anchor_dir), project="example", explicit_cwd=True),
            agent_name="example",
            placement_anchor_dir=norm_path(str(anchor_dir)),
            allow_additional_anchor=True,
        )
        await manager.stop_session(sess.session_id)
        return sess.session_id
    add_sid = asyncio.run(_create_and_stop_additional())
    tmp_db.execute_write("UPDATE sessions SET updated_at=? WHERE id=?", (old_ts, add_sid))

    gc_result = manager.gc(now=time.time())
    assert "legacy-pre-upgrade" not in gc_result["pruned"]
    assert add_sid not in gc_result["pruned"]

    # Restart daemon and confirm both survive and still enforce admission.
    restarted = SessionManager(tmp_db, retention=RetentionConfig(vacuum=False))
    assert restarted.get_session("legacy-pre-upgrade", exact=True) is not None
    assert restarted.get_session(add_sid, exact=True) is not None
    async def _verify_blocked() -> None:
        with pytest.raises(PlacementAdmissionError) as e_wt:
            await restarted.start_session(
                SpawnTarget(type="local", cwd=str(wt_dir), project="example", worktree_id="wt-pre-upgrade"),
                agent_name="example",
            )
        assert e_wt.value.code == "placement_assigned"
        with pytest.raises(PlacementAdmissionError) as e_anc:
            await restarted.start_session(
                SpawnTarget(type="local", cwd=str(anchor_dir), project="example", explicit_cwd=True),
                agent_name="example",
                placement_anchor_dir=norm_path(str(anchor_dir)),
                allow_additional_anchor=False,
            )
        assert e_anc.value.code == "anchor_additional_requires_break_glass"
    asyncio.run(_verify_blocked())


def test_failed_handoff_preserves_predecessor_ownership_against_cli_registration(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed handoff successor spawn must not clobber the active predecessor's ownership lock."""
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-pred-live"])
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_session_hosting",
        AsyncMock(return_value=SimpleNamespace(changed=lambda _m: False)),
    )
    wt_dir = tmp_path / "wt-failed-handoff"
    wt_dir.mkdir()
    manager = SessionManager(tmp_db)
    target = SpawnTarget(
        type="local", cwd=str(wt_dir), project="example", worktree_id="wt-failed-handoff",
        explicit_cwd=True,
    )

    async def exercise() -> None:
        pred = await manager.start_session(target, agent_name="example")
        assert pred.status == SessionStatus.IDLE

        # Fail the successor launch inside _connect_via_session_host.
        async def _boom(self: SessionManager, _t: SpawnTarget, **_kw: Any) -> Any:
            raise RuntimeError("injected successor failure")

        monkeypatch.setattr(SessionManager, "_connect_via_session_host", _boom)
        with pytest.raises(RuntimeError):
            await manager.handoff_session(pred.session_id, seed_text="brief")

        # Predecessor is still active and still owns worktree_ownership -> CLI must be refused!
        cli_status = tmp_db.register_live_session(
            session_id="cli-after-failed-handoff",
            machine=local_machine_key(),
            worktree_id="wt-failed-handoff",
            repo="example",
            branch="main",
            cwd=str(wt_dir),
            pid=8888,
            role="worker",
            now=time.time(),
        )
        assert cli_status == "reserved"

    asyncio.run(exercise())


def test_noncanonical_anchor_persists_canonical_dir_for_assignment_and_custody(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Anchor created through a relative/symlink path still blocks direct-anchor and custody bypass."""
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-rel-anchor"])
    real_anchor = tmp_path / "real-anchor"
    nested = real_anchor / "sub"
    nested.mkdir(parents=True)
    alias_anchor = str(nested / "..")  # distinct spelling resolving to real_anchor

    manager = SessionManager(tmp_db)
    async def exercise() -> None:
        # 1. Direct-anchor created with non-canonical spelling and worktree_id=None.
        incumbent = await manager.start_session(
            SpawnTarget(type="local", cwd=alias_anchor, project="example", explicit_cwd=True),
            agent_name="example",
            placement_anchor_dir=norm_path(alias_anchor),
            allow_additional_anchor=False,
        )
        # 2. Second direct-anchor targeting real_anchor (no additional-anchor) is refused.
        with pytest.raises(PlacementAdmissionError) as refused:
            await manager.start_session(
                SpawnTarget(type="local", cwd=str(real_anchor), project="example", explicit_cwd=True),
                agent_name="example",
                placement_anchor_dir=norm_path(str(real_anchor)),
                allow_additional_anchor=False,
            )
        assert refused.value.code == "anchor_additional_requires_break_glass"

        # 3. Retained runtime custody on incumbent blocks even additional-anchor at real_anchor.
        owner = RuntimeInstallation(
            "installation-rel", "source-rel", str(tmp_db.db_path.parent), str(tmp_db.db_path.absolute()),
        )
        epoch = tmp_db.initialize_runtime_epoch(owner)
        admission = tmp_db.enroll_runtime_producer(
            owner, epoch.epoch, RuntimeProducer("frontend-rel", 202, "native-birth-rel"),
        )
        tmp_db.execute_write(
            "INSERT INTO turns(session_id,turn_index,prompt,runtime_custody_json) VALUES (?,?,?,?)",
            (incumbent.session_id, 0, "held", admission.document()),
        )
        with pytest.raises(PlacementAdmissionError) as custody_blocked:
            await manager.start_session(
                SpawnTarget(type="local", cwd=str(real_anchor), project="example", explicit_cwd=True),
                agent_name="example",
                placement_anchor_dir=norm_path(str(real_anchor)),
                allow_additional_anchor=True,
            )
        assert custody_blocked.value.code == "anchor_custody_held"

    asyncio.run(exercise())


def test_discover_local_agents_loads_capability_maps_once_for_many_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovering N projects must not re-read/re-parse repos.yaml or projects.yaml per project."""
    import yaml
    from agent_bridge.agent_registry import discover_local_agents

    proj_lines = ["projects:"]
    repo_lines = ["repos:"]
    for i in range(12):
        pdir = tmp_path / f"proj-{i}"
        pdir.mkdir()
        proj_lines.append(f"  proj-{i}:")
        proj_lines.append(f'    anchor: "{pdir.as_posix()}"')
        if i % 3 == 0:
            repo_lines.append(f"  proj-{i}:")
            repo_lines.append("    class: singleton")
        elif i % 3 == 1:
            repo_lines.append(f"  proj-{i}:")
            repo_lines.append("    class: worktree")

    projects_yaml = tmp_path / "projects.yaml"
    repos_yaml = tmp_path / "repos.yaml"
    projects_yaml.write_text("\n".join(proj_lines) + "\n", encoding="utf-8")
    repos_yaml.write_text("\n".join(repo_lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(projects_yaml))
    monkeypatch.setenv("AGENT_WORKTREES_REPOS_YAML", str(repos_yaml))

    parse_count = 0
    real_safe_load = yaml.safe_load

    def _counting_safe_load(*args: Any, **kwargs: Any) -> Any:
        nonlocal parse_count
        parse_count += 1
        return real_safe_load(*args, **kwargs)

    monkeypatch.setattr(yaml, "safe_load", _counting_safe_load)
    discovered = discover_local_agents()
    assert len(discovered) == 12
    assert discovered["proj-0"].supports_worktrees is False
    assert discovered["proj-1"].supports_worktrees is True
    assert discovered["proj-2"].supports_worktrees is True
    assert parse_count <= 2, f"expected O(1) YAML parses, got {parse_count}"


def test_canonical_cli_registration_blocks_realpath_directory_and_anchor_create(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A directory-only CLI registered via a symlink/alias path blocks real-path directory & anchor creates."""
    real_dir = tmp_path / "real-checkout"
    real_dir.mkdir()
    alias_dir = tmp_path / "symlink-alias"
    try:
        alias_dir.symlink_to(real_dir, target_is_directory=True)
        cli_cwd = str(alias_dir)
    except OSError:
        # Windows without Developer Mode symlink privilege: simulate canonical alias mapping.
        alias_dir.mkdir()
        cli_cwd = str(alias_dir)
        real_canon = norm_path(str(real_dir))
        alias_lex = norm_path(cli_cwd)
        orig_norm = norm_path
        monkeypatch.setattr(
            "agent_bridge.placement_admission.norm_path",
            lambda p: real_canon if p and orig_norm(p) == alias_lex else orig_norm(p),
        )

    assert tmp_db.register_live_session(
        session_id="cli-symlink-live",
        machine=local_machine_key(),
        worktree_id=None,
        repo="example",
        branch="main",
        cwd=cli_cwd,
        pid=9090,
        role="worker",
        now=time.time(),
    ) == "live"
    row = tmp_db.get_live_session("cli-symlink-live")
    assert row is not None
    assert row["cwd"] == cli_cwd
    assert row["canonical_cwd"] == norm_path(str(real_dir))

    manager = SessionManager(tmp_db)
    async def exercise() -> None:
        with pytest.raises(PlacementAdmissionError) as dir_blocked:
            await manager.start_session(
                SpawnTarget(type="local", cwd=str(real_dir), explicit_cwd=True),
                agent_name=None,
            )
        assert dir_blocked.value.code == "placement_assigned"

        with pytest.raises(PlacementAdmissionError) as anc_blocked:
            await manager.start_session(
                SpawnTarget(type="local", cwd=str(real_dir), project="example", explicit_cwd=True),
                agent_name="example",
                placement_anchor_dir=norm_path(str(real_dir)),
                allow_additional_anchor=False,
            )
        assert anc_blocked.value.code == "anchor_additional_requires_break_glass"

    asyncio.run(exercise())


def test_resume_restores_directory_reservation_and_blocks_cli_race(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Directory-only create -> stop -> resume restores canonical-dir ownership and rejects live CLI races."""
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-dir-resume"])
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_session_hosting",
        AsyncMock(return_value=SimpleNamespace(changed=lambda _m: False)),
    )
    dir_a = tmp_path / "dir-resume-a"
    dir_b = tmp_path / "dir-resume-b"
    dir_a.mkdir()
    dir_b.mkdir()
    manager = SessionManager(tmp_db)

    async def exercise() -> None:
        # Order A: create -> stop -> resume restores ownership -> CLI registration returns 'reserved'.
        sess_a = await manager.start_session(
            SpawnTarget(type="local", cwd=str(dir_a), explicit_cwd=True),
            agent_name=None,
        )
        await manager.stop_session(sess_a.session_id)
        resumed = await manager.resume_session(sess_a.session_id, drain=False)
        assert resumed.status == SessionStatus.IDLE
        cli_a = tmp_db.register_live_session(
            session_id="cli-race-after-resume",
            machine=local_machine_key(),
            worktree_id=None,
            repo="example",
            branch="main",
            cwd=str(dir_a),
            pid=9191,
            role="worker",
            now=time.time(),
        )
        assert cli_a == "reserved"

        # Order B: create -> stop -> fresh CLI registers -> resume refuses with placement_assigned.
        sess_b = await manager.start_session(
            SpawnTarget(type="local", cwd=str(dir_b), explicit_cwd=True),
            agent_name=None,
        )
        await manager.stop_session(sess_b.session_id)
        cli_b = tmp_db.register_live_session(
            session_id="cli-before-resume",
            machine=local_machine_key(),
            worktree_id=None,
            repo="example",
            branch="main",
            cwd=str(dir_b),
            pid=9292,
            role="worker",
            now=time.time(),
        )
        assert cli_b == "live"
        with pytest.raises(PlacementAdmissionError) as blocked:
            await manager.resume_session(sess_b.session_id, drain=False)
        assert blocked.value.code == "placement_assigned"

    asyncio.run(exercise())


def test_inventory_only_root_with_no_exposed_agent_enforces_anchor_guard(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Registered inventory_sources roots enforce anchor break-glass even when resolver.agents is empty."""
    from agent_bridge.agent_registry import AgentConfig

    anchor_dir = tmp_path / "inventory-only-repo"
    anchor_dir.mkdir()
    inv_cfg = AgentConfig(
        name="inventory:hidden-repo",
        project="hidden-repo",
        cwd=str(anchor_dir),
        worktree_discovery=True,
        supports_worktrees=True,
    )
    resolver = SimpleNamespace(agents={}, inventory_sources={"inventory:hidden-repo": inv_cfg})
    manager = SessionManager(tmp_db)
    target = SpawnTarget(type="local", cwd=str(anchor_dir), explicit_cwd=True)

    with pytest.raises(PlacementAdmissionError) as refused:
        enforce_anchor_policy(
            StartSessionRequest(target_dir=str(anchor_dir)),
            target, resolver, manager,
        )
    assert refused.value.code == "anchor_direct_requires_break_glass"


def test_superseded_anchor_predecessor_with_retained_custody_blocks_additional_anchor(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retained turn custody on a superseded anchor predecessor still blocks additional-anchor."""
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-anc-pred", "native-anc-succ"])
    anchor_dir = tmp_path / "superseded-custody-anchor"
    anchor_dir.mkdir()
    manager = SessionManager(tmp_db)

    async def exercise() -> None:
        pred = await manager.start_session(
            SpawnTarget(type="local", cwd=str(anchor_dir), project="example", explicit_cwd=True),
            agent_name="example",
            placement_anchor_dir=norm_path(str(anchor_dir)),
            allow_additional_anchor=False,
        )
        owner = RuntimeInstallation(
            "installation-sup", "source-sup", str(tmp_db.db_path.parent), str(tmp_db.db_path.absolute()),
        )
        epoch = tmp_db.initialize_runtime_epoch(owner)
        admission = tmp_db.enroll_runtime_producer(
            owner, epoch.epoch, RuntimeProducer("frontend-sup", 303, "native-birth-sup"),
        )
        tmp_db.execute_write(
            "INSERT INTO turns(session_id,turn_index,prompt,runtime_custody_json) VALUES (?,?,?,?)",
            (pred.session_id, 0, "held-turn", admission.document()),
        )
        # Link succession so pred becomes superseded (successor_id IS NOT NULL).
        succ = await manager.start_session(
            SpawnTarget(type="local", cwd=str(anchor_dir), project="example", explicit_cwd=True),
            agent_name="example",
            placement_anchor_dir=norm_path(str(anchor_dir)),
            allow_additional_anchor=False,
            replace_session_id=pred.session_id,
        )
        tmp_db.link_succession(pred.session_id, succ.session_id, time.time())
        pred.successor_id = succ.session_id

        # Additional-anchor at the same anchor must still inspect historical/superseded custody and refuse!
        with pytest.raises(PlacementAdmissionError) as custody_blocked:
            await manager.start_session(
                SpawnTarget(type="local", cwd=str(anchor_dir), project="example", explicit_cwd=True),
                agent_name="example",
                placement_anchor_dir=norm_path(str(anchor_dir)),
                allow_additional_anchor=True,
            )
        assert custody_blocked.value.code == "anchor_custody_held"
        assert custody_blocked.value.extra.get("existing_session_id") == pred.session_id

    asyncio.run(exercise())


def test_migrated_null_canonical_cwd_live_registration_blocks_realpath_create_and_backfills(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-upgrade live_sessions rows with canonical_cwd=NULL still block real-path create and backfill."""
    real_dir = tmp_path / "migrated-real"
    real_dir.mkdir()
    alias_dir = tmp_path / "migrated-alias"
    try:
        alias_dir.symlink_to(real_dir, target_is_directory=True)
        cli_cwd = str(alias_dir)
    except OSError:
        alias_dir.mkdir()
        cli_cwd = str(alias_dir)
        real_canon = norm_path(str(real_dir))
        alias_lex = norm_path(cli_cwd)
        orig_norm = norm_path
        monkeypatch.setattr(
            "agent_bridge.placement_admission.norm_path",
            lambda p: real_canon if p and orig_norm(p) == alias_lex else orig_norm(p),
        )

    now = time.time()
    # Simulate a migrated pre-upgrade row where canonical_cwd is NULL.
    tmp_db.execute_write(
        "INSERT INTO live_sessions "
        "(session_id, machine, cwd, canonical_cwd, worktree_id, repo, branch, pid, role, status, registered_at, updated_at) "
        "VALUES (?, ?, ?, NULL, NULL, 'example', 'main', 9393, 'worker', 'live', ?, ?)",
        ("cli-migrated", local_machine_key(), cli_cwd, now, now),
    )

    manager = SessionManager(tmp_db)
    async def exercise() -> None:
        with pytest.raises(PlacementAdmissionError) as blocked:
            await manager.start_session(
                SpawnTarget(type="local", cwd=str(real_dir), explicit_cwd=True),
                agent_name=None,
            )
        assert blocked.value.code == "placement_assigned"

    asyncio.run(exercise())

    # An ID-only heartbeat backfills canonical_cwd outside _write_lock.
    assert tmp_db.register_live_session(
        session_id="cli-migrated",
        machine=None,
        cwd=None,
        worktree_id=None,
        repo=None,
        branch=None,
        pid=9393,
        role=None,
        now=time.time(),
    ) == "live"
    row = tmp_db.get_live_session("cli-migrated")
    assert row is not None and row["canonical_cwd"] == norm_path(str(real_dir))


def test_unnamed_acp_new_session_enforces_placement_and_anchor_guard(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unnamed ACP session/new enforces both directory assignment and worktree-capable anchor guard."""
    from typing import cast
    from acp import RequestError
    from agent_bridge.acp_agent import BridgeAgent

    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-acp-1", "native-acp-2"])
    assigned_dir = tmp_path / "acp-assigned"
    anchor_dir = tmp_path / "acp-anchor"
    assigned_dir.mkdir()
    anchor_dir.mkdir()

    cfg = SimpleNamespace(
        name="example", project="example", type="local", cwd=str(anchor_dir),
        supports_worktrees=True,
    )
    resolver = SimpleNamespace(agents={"example": cfg})
    manager = SessionManager(tmp_db)
    manager.set_resolver(resolver)
    bridge_agent = BridgeAgent(manager, resolver=cast(Any, resolver))

    async def exercise() -> None:
        # 1. First unnamed ACP new_session in assigned_dir succeeds.
        first = await bridge_agent.new_session(cwd=str(assigned_dir))
        assert first.session_id

        # 2. Second unnamed ACP new_session in the same assigned_dir is refused!
        with pytest.raises(RequestError) as dup_err:
            await bridge_agent.new_session(cwd=str(assigned_dir))
        assert isinstance(dup_err.value.data, dict)
        assert dup_err.value.data["code"] == "placement_assigned"

        # 3. Unnamed ACP new_session targeting a worktree-capable anchor root requires break-glass!
        with pytest.raises(RequestError) as anc_err:
            await bridge_agent.new_session(cwd=str(anchor_dir))
        assert isinstance(anc_err.value.data, dict)
        assert anc_err.value.data["code"] == "anchor_direct_requires_break_glass"

    asyncio.run(exercise())


def test_surviving_host_reattach_restores_directory_ownership_and_cleans_up_on_failure(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Surviving Session Host reattach restores directory ownership; failed reattach cleans up lock."""
    from agent_bridge.session_state import publish

    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-reattach-a", "native-reattach-b"])
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_session_hosting",
        AsyncMock(return_value=SimpleNamespace(changed=lambda _m: False)),
    )
    dir_ok = tmp_path / "dir-reattach-ok"
    dir_fail = tmp_path / "dir-reattach-fail"
    dir_ok.mkdir()
    dir_fail.mkdir()
    manager = SessionManager(tmp_db)

    async def exercise() -> None:
        # 1. Surviving-Host reattach returns early via reattached=True -> ownership MUST be restored.
        sess_ok = await manager.start_session(
            SpawnTarget(type="local", cwd=str(dir_ok), explicit_cwd=True),
            agent_name=None,
        )
        await manager.stop_session(sess_ok.session_id)

        async def _fake_reattach_ok(self: SessionManager, s: Any, **_kw: Any) -> bool:
            publish(s, status=SessionStatus.IDLE)
            self._db.update_session_status(s.session_id, SessionStatus.IDLE.value, time.time())
            return True

        monkeypatch.setattr(SessionManager, "_try_reattach_live_host", _fake_reattach_ok)
        resumed = await manager.resume_session(sess_ok.session_id, drain=False)
        assert resumed.status == SessionStatus.IDLE
        cli_blocked = tmp_db.register_live_session(
            session_id="cli-after-reattach",
            machine=local_machine_key(),
            worktree_id=None,
            repo="example",
            branch="main",
            cwd=str(dir_ok),
            pid=9494,
            role="worker",
            now=time.time(),
        )
        assert cli_blocked == "reserved"

        # 2. Failed reattach cleans up ownership & restores STOPPED -> CLI registration not stranded.
        sess_fail = await manager.start_session(
            SpawnTarget(type="local", cwd=str(dir_fail), explicit_cwd=True),
            agent_name=None,
        )
        await manager.stop_session(sess_fail.session_id)

        async def _fake_reattach_boom(self: SessionManager, _s: Any, **_kw: Any) -> bool:
            raise RuntimeError("injected reattach failure")

        monkeypatch.setattr(SessionManager, "_try_reattach_live_host", _fake_reattach_boom)
        with pytest.raises(RuntimeError, match="injected reattach failure"):
            await manager.resume_session(sess_fail.session_id, drain=False)
        assert sess_fail.status == SessionStatus.STOPPED
        cli_allowed = tmp_db.register_live_session(
            session_id="cli-after-failed-reattach",
            machine=local_machine_key(),
            worktree_id=None,
            repo="example",
            branch="main",
            cwd=str(dir_fail),
            pid=9595,
            role="worker",
            now=time.time(),
        )
        assert cli_allowed == "live"

    asyncio.run(exercise())


def test_core_v2_facade_routes_local_http_and_acp_starts_to_enforcing_manager(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With CoreV2SessionFacade enabled on Linux, both local ACP and target-dir-less HTTP starts use legacy admission."""
    from typing import cast
    from acp import RequestError
    from agent_bridge.acp_agent import BridgeAgent
    from agent_bridge.core_v2.engine import SessionEngine
    from agent_bridge.core_v2.facade import CoreV2SessionFacade
    from agent_bridge.core_v2.session_view import SessionRegistryStore
    from agent_bridge.core_v2.transport_builder import supports_core_v2_target as _orig_supports

    monkeypatch.setattr(
        "agent_bridge.core_v2.facade.supports_core_v2_target",
        lambda target, *, extra_kwargs=None: _orig_supports(
            target, extra_kwargs=extra_kwargs, platform="linux",
        ),
    )
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-v2-acp", "native-v2-http"])
    assigned_dir = tmp_path / "v2-assigned"
    anchor_dir = tmp_path / "v2-anchor"
    assigned_dir.mkdir()
    anchor_dir.mkdir()

    cfg = SimpleNamespace(
        name="example", project="example", type="local", cwd=str(anchor_dir),
        supports_worktrees=True,
    )
    resolver = SimpleNamespace(agents={"example": cfg})
    legacy = SessionManager(tmp_db)
    legacy.set_resolver(resolver)

    def _forbid_v2(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("Core V2 start must not bypass local placement admission")

    facade = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=SessionEngine(tmp_path / "v2.db", driver_factory=cast(Any, _forbid_v2)),
        registry=SessionRegistryStore(tmp_db.db_path),
        transport_factory=cast(Any, _forbid_v2),
        enabled=True,
    )
    bridge_agent = BridgeAgent(cast(Any, facade), resolver=cast(Any, resolver))

    async def exercise_acp() -> None:
        first = await bridge_agent.new_session(cwd=str(assigned_dir))
        assert first.session_id
        with pytest.raises(RequestError) as dup_err:
            await bridge_agent.new_session(cwd=str(assigned_dir))
        assert isinstance(dup_err.value.data, dict)
        assert dup_err.value.data["code"] == "placement_assigned"

        with pytest.raises(RequestError) as anc_err:
            await bridge_agent.new_session(cwd=str(anchor_dir))
        assert isinstance(anc_err.value.data, dict)
        assert anc_err.value.data["code"] == "anchor_direct_requires_break_glass"

    asyncio.run(exercise_acp())

    # Target-dir-less HTTP POST (local default cwd) also routes through the enforcing legacy manager.
    monkeypatch.chdir(tmp_path)
    app = FastAPI()
    app.state.session_manager = facade
    app.state.resolver = resolver
    app.state.ready = True
    app.include_router(sessions_route.router)
    with TestClient(app) as api:
        resp = api.post("/api/v1/sessions", json={})
        assert resp.status_code == 201
        assert facade.has_v2_sessions() is False


def test_pre_upgrade_worktree_resume_reserves_persisted_cwd_both_orders(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resuming a pre-upgrade worktree session (no placement_dir) reserves its persisted CWD in both orders."""
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-pre-res-a", "native-pre-res-b"])
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_session_hosting",
        AsyncMock(return_value=SimpleNamespace(changed=lambda _m: False)),
    )
    wt_a = tmp_path / "pre-wt-a"
    wt_b = tmp_path / "pre-wt-b"
    wt_a.mkdir()
    wt_b.mkdir()
    now = time.time()

    for sid, wid, wdir, nid in (
        ("pre-wt-sess-a", "wt-pre-a", wt_a, "native-pre-a"),
        ("pre-wt-sess-b", "wt-pre-b", wt_b, "native-pre-b"),
    ):
        target = SpawnTarget(
            type="local", cwd=str(wdir), project="example", worktree_id=wid, explicit_cwd=False,
        )
        tmp_db.create_session(
            sid, sid, "example", str(wdir), "local", "stopped", now,
            target_json=target.to_json(), config_json=None,
        )
        tmp_db.update_session_acp_id(sid, nid)

    manager = SessionManager(tmp_db)

    async def exercise() -> None:
        # Order A: resume pre-upgrade worktree -> directory-only CLI registration (worktree_id=None) is 'reserved'.
        resumed = await manager.resume_session("pre-wt-sess-a", drain=False)
        assert resumed.status == SessionStatus.IDLE
        cli_a = tmp_db.register_live_session(
            session_id="cli-dir-only-a",
            machine=local_machine_key(),
            worktree_id=None,
            repo="example",
            branch="main",
            cwd=str(wt_a),
            pid=9601,
            role="worker",
            now=time.time(),
        )
        assert cli_a == "reserved"

        # Order B: directory-only CLI commits first -> resuming pre-upgrade worktree refuses with placement_assigned.
        cli_b = tmp_db.register_live_session(
            session_id="cli-dir-only-b",
            machine=local_machine_key(),
            worktree_id=None,
            repo="example",
            branch="main",
            cwd=str(wt_b),
            pid=9602,
            role="worker",
            now=time.time(),
        )
        assert cli_b == "live"
        with pytest.raises(PlacementAdmissionError) as blocked:
            await manager.resume_session("pre-wt-sess-b", drain=False)
        assert blocked.value.code == "placement_assigned"

    asyncio.run(exercise())


def test_resolver_backed_anchor_handoff_preserves_direct_and_additional_scope(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Handoff of direct-anchor and additional-anchor sessions succeeds with resolver attached, keeping custody checks."""
    _patch_fake_local_spawn(
        monkeypatch,
        acp_ids=["native-anc-1", "native-anc-2", "native-anc-add-1", "native-anc-add-2", "native-anc-add-3"],
    )
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_session_hosting",
        AsyncMock(return_value=SimpleNamespace(changed=lambda _m: False)),
    )
    anchor_dir = tmp_path / "handoff-anchor-repo"
    anchor_dir.mkdir()
    cfg = SimpleNamespace(
        name="example", project="example", type="local", cwd=str(anchor_dir),
        supports_worktrees=True,
    )
    resolver = SimpleNamespace(agents={"example": cfg})
    manager = SessionManager(tmp_db)
    manager.set_resolver(resolver)

    async def exercise() -> None:
        # 1. Direct-anchor session hands off cleanly with resolver attached.
        direct_1 = await manager.start_session(
            SpawnTarget(type="local", cwd=str(anchor_dir), project="example", explicit_cwd=True),
            agent_name="example",
            placement_anchor_dir=norm_path(str(anchor_dir)),
            allow_additional_anchor=False,
        )
        direct_2 = await manager.handoff_session(direct_1.session_id, seed_text="direct-brief")
        assert direct_2.session_id != direct_1.session_id
        assert direct_1.successor_id == direct_2.session_id

        # 2. Additional-anchor session hands off cleanly beside direct_2.
        add_1 = await manager.start_session(
            SpawnTarget(type="local", cwd=str(anchor_dir), project="example", explicit_cwd=True),
            agent_name="example",
            placement_anchor_dir=norm_path(str(anchor_dir)),
            allow_additional_anchor=True,
        )
        add_2 = await manager.handoff_session(add_1.session_id, seed_text="add-brief")
        assert add_2.session_id != add_1.session_id
        assert add_1.successor_id == add_2.session_id

        # 3. Retained custody on unrelated session direct_2 still blocks handoff of add_2!
        owner = RuntimeInstallation(
            "installation-ho", "source-ho", str(tmp_db.db_path.parent), str(tmp_db.db_path.absolute()),
        )
        epoch = tmp_db.initialize_runtime_epoch(owner)
        admission = tmp_db.enroll_runtime_producer(
            owner, epoch.epoch, RuntimeProducer("frontend-ho", 404, "native-birth-ho"),
        )
        tmp_db.execute_write(
            "INSERT INTO turns(session_id,turn_index,prompt,runtime_custody_json) VALUES (?,?,?,?)",
            (direct_2.session_id, 99, "held-unrelated", admission.document()),
        )
        with pytest.raises(PlacementAdmissionError) as custody_blocked:
            await manager.handoff_session(add_2.session_id, seed_text="blocked-brief")
        assert custody_blocked.value.code == "anchor_custody_held"

    asyncio.run(exercise())


def test_legacy_symlinked_managed_session_blocks_realpath_create(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stopped pre-upgrade managed session with symlinked target_dir (no placement_dir) blocks realpath create."""
    real_dir = tmp_path / "legacy-real"
    real_dir.mkdir()
    alias_dir = tmp_path / "legacy-alias"
    try:
        alias_dir.symlink_to(real_dir, target_is_directory=True)
        legacy_cwd = str(alias_dir)
    except OSError:
        alias_dir.mkdir()
        legacy_cwd = str(alias_dir)
        real_canon = norm_path(str(real_dir))
        alias_lex = norm_path(legacy_cwd)
        orig_norm = norm_path
        monkeypatch.setattr(
            "agent_bridge.placement_admission.norm_path",
            lambda p: real_canon if p and orig_norm(p) == alias_lex else orig_norm(p),
        )

    legacy_target = SpawnTarget(type="local", cwd=legacy_cwd, explicit_cwd=True)
    tmp_db.create_session(
        "legacy-symlink-managed", "lsm", None, legacy_cwd, "local", "stopped", time.time(),
        target_json=legacy_target.to_json(), config_json=None,
    )
    manager = SessionManager(tmp_db)

    async def exercise() -> None:
        with pytest.raises(PlacementAdmissionError) as blocked:
            await manager.start_session(
                SpawnTarget(type="local", cwd=str(real_dir), explicit_cwd=True),
                agent_name=None,
            )
        assert blocked.value.code == "placement_assigned"

    asyncio.run(exercise())


def test_subdirectory_and_nested_repo_checkout_root_admission(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Subdirectory targets resolve containing git checkout root in both orders while respecting nested repos."""
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-root", "native-nested", "native-sub"])
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    sub_src = checkout / "src"
    sub_src.mkdir()
    nested = checkout / "vendor" / "nested-repo"
    (nested / ".git").mkdir(parents=True)
    nested_lib = nested / "lib"
    nested_lib.mkdir()

    manager = SessionManager(tmp_db)

    async def exercise() -> None:
        # 1. Root -> subdirectory refused.
        root_sess = await manager.start_session(
            SpawnTarget(type="local", cwd=str(checkout), explicit_cwd=True),
            agent_name=None,
        )
        with pytest.raises(PlacementAdmissionError) as sub_blocked:
            await manager.start_session(
                SpawnTarget(type="local", cwd=str(sub_src), explicit_cwd=True),
                agent_name=None,
            )
        assert sub_blocked.value.code == "placement_assigned"

        # 2. Nested repository with its own .git is independent and allowed!
        nested_sess = await manager.start_session(
            SpawnTarget(type="local", cwd=str(nested_lib), explicit_cwd=True),
            agent_name=None,
        )
        assert nested_sess.acp_session_id == "native-nested"

        # 3. Reverse order (subdirectory -> root) also refused.
        await manager.end_session(root_sess.session_id)
        sub_sess = await manager.start_session(
            SpawnTarget(type="local", cwd=str(sub_src), explicit_cwd=True),
            agent_name=None,
        )
        assert sub_sess.acp_session_id == "native-sub"
        with pytest.raises(PlacementAdmissionError) as root_blocked:
            await manager.start_session(
                SpawnTarget(type="local", cwd=str(checkout), explicit_cwd=True),
                agent_name=None,
            )
        assert root_blocked.value.code == "placement_assigned"

    asyncio.run(exercise())


def test_worktree_id_create_refuses_occupied_resolved_checkout_before_plugin_preparation(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worktree-ID create with provisional anchor CWD refuses occupied checkout BEFORE prepare_local_plugins."""
    anchor_dir = tmp_path / "anchor-preplug"
    wt_dir = tmp_path / "wt-preplug"
    anchor_dir.mkdir()
    wt_dir.mkdir()

    # Seed stopped directory-only incumbent at wt_dir.
    incumbent_target = SpawnTarget(type="local", cwd=str(wt_dir), explicit_cwd=True)
    tmp_db.create_session(
        "dir-incumbent-preplug", "dip", None, str(wt_dir), "local", "stopped", time.time(),
        target_json=incumbent_target.to_json(),
        placement_explicit_dir=norm_path(str(wt_dir)),
    )
    manager = SessionManager(tmp_db)

    plugin_prep = AsyncMock(side_effect=AssertionError("prepare_local_plugins must not run on refused placement"))
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    monkeypatch.setattr("agent_bridge.hosting_policy.require_path_hosting", lambda *_a, **_k: None)
    monkeypatch.setattr("agent_bridge.venue_plugins.prepare_local_plugins", plugin_prep)
    monkeypatch.setattr(
        "agent_bridge.transport._resolve_worktree",
        AsyncMock(return_value={
            "launch": {
                "work_dir": str(wt_dir),
                "cmd": ["copilot"],
                "env": {},
                "worktree_id": "wt-preplug",
            },
        }),
    )

    wt_target = SpawnTarget(
        type="local", cwd=str(anchor_dir), project="example", worktree_id="wt-preplug",
        explicit_cwd=False, local_plugin_preparation=True,
    )

    async def exercise() -> None:
        with pytest.raises(PlacementAdmissionError) as refused:
            await manager.start_session(wt_target, agent_name="example")
        assert refused.value.code == "placement_assigned"

    asyncio.run(exercise())
    plugin_prep.assert_not_awaited()


def test_stale_cli_fenced_during_managed_admission_cannot_revive_via_events_or_progress(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Managed admission marks stale CLI rows taken-over so events/progress cannot revive freshness."""
    wt_dir = tmp_path / "wt-stale-fence"
    wt_dir.mkdir()
    stale_ts = time.time() - 3600.0
    assert tmp_db.register_live_session(
        session_id="cli-stale-fence",
        machine=local_machine_key(),
        worktree_id="wt-stale-fence",
        repo="example",
        branch="main",
        cwd=str(wt_dir),
        pid=9701,
        role="worker",
        now=stale_ts,
    ) == "live"

    target = SpawnTarget(
        type="local", cwd=str(wt_dir), project="example", worktree_id="wt-stale-fence",
        explicit_cwd=True,
    )
    tmp_db.create_session(
        "managed-fence-owner", "mfo", "example", str(wt_dir), "local", "starting", time.time(),
        target_json=target.to_json(),
        placement_worktree_id="wt-stale-fence",
        placement_explicit_dir=norm_path(str(wt_dir)),
    )
    fenced = tmp_db.get_live_session("cli-stale-fence")
    assert fenced is not None and fenced["status"] == "taken-over"

    now = time.time()
    tmp_db.update_live_turn_state(
        "cli-stale-fence", turn_state="running", last_activity_at=now,
    )
    assert tmp_db.update_live_progress(
        "cli-stale-fence", latest_progress='{"step":"late"}', now=now,
    ) is False
    after = tmp_db.get_live_session("cli-stale-fence")
    assert after is not None
    assert after["status"] == "taken-over"
    assert after["updated_at"] == stale_ts


def test_active_resumed_predecessor_with_successor_id_still_blocks_placement_create(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After A->B handoff, stopping B, resuming A, and ending B leaves A active and blocking creates."""
    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-p-a", "native-p-b", "native-p-c"])
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_session_hosting",
        AsyncMock(return_value=SimpleNamespace(changed=lambda _m: False)),
    )
    wt_dir = tmp_path / "wt-resumed-pred"
    wt_dir.mkdir()
    manager = SessionManager(tmp_db)
    target = SpawnTarget(
        type="local", cwd=str(wt_dir), project="example", worktree_id="wt-resumed-pred",
        explicit_cwd=True,
    )

    async def exercise() -> None:
        sess_a = await manager.start_session(target, agent_name="example")
        sess_b = await manager.handoff_session(sess_a.session_id, seed_text="brief")
        assert sess_a.successor_id == sess_b.session_id

        await manager.stop_session(sess_b.session_id)
        resumed_a = await manager.resume_session(sess_a.session_id, drain=False)
        assert resumed_a.status == SessionStatus.IDLE
        assert resumed_a.successor_id == sess_b.session_id

        await manager.end_session(sess_b.session_id)

        # Active resumed predecessor A MUST still block a new directory-targeted create!
        with pytest.raises(PlacementAdmissionError) as blocked:
            await manager.start_session(
                SpawnTarget(type="local", cwd=str(wt_dir), explicit_cwd=True),
                agent_name=None,
            )
        assert blocked.value.code == "placement_assigned"
        assert blocked.value.extra.get("existing_session_id") == sess_a.session_id

        # Stopping reactivated A MUST keep its assignment across GC and daemon restart!
        await manager.stop_session(sess_a.session_id)
        future = time.time() + 10 * 86400
        assert sess_a.session_id not in tmp_db.gc_eligible_session_ids(["stopped", "ended"], future)
        assert sess_a.session_id not in manager.gc(now=future)["pruned"]
        with pytest.raises(PlacementAdmissionError) as blocked_stopped:
            await manager.start_session(
                SpawnTarget(type="local", cwd=str(wt_dir), explicit_cwd=True),
                agent_name=None,
            )
        assert blocked_stopped.value.code == "placement_assigned"
        assert blocked_stopped.value.extra.get("existing_session_id") == sess_a.session_id

        # Simulate daemon restart: reloaded A still blocks new creates and resists GC.
        from agent_bridge.models import RetentionConfig

        restarted = SessionManager(tmp_db, retention=RetentionConfig(vacuum=False))
        assert restarted.get_session(sess_a.session_id, exact=True) is not None
        assert sess_a.session_id not in restarted.gc(now=future)["pruned"]
        with pytest.raises(PlacementAdmissionError) as blocked_restart:
            await restarted.start_session(
                SpawnTarget(type="local", cwd=str(wt_dir), explicit_cwd=True),
                agent_name=None,
            )
        assert blocked_restart.value.code == "placement_assigned"
        assert blocked_restart.value.extra.get("existing_session_id") == sess_a.session_id

        # Explicitly ending A finally releases the placement and allows fresh creation.
        await restarted.end_session(sess_a.session_id)
        assert tmp_db.get_session(sess_a.session_id) is None
        fresh = await restarted.start_session(
            SpawnTarget(type="local", cwd=str(wt_dir), explicit_cwd=True),
            agent_name=None,
        )
        assert fresh.session_id != sess_a.session_id

    asyncio.run(exercise())


def test_admission_directory_checks_do_not_scale_filesystem_scans_with_roster_size(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Persisted placement_dir avoids per-session fs scans; legacy rows are cached across stages."""
    from agent_bridge import placement_admission as pa

    now = time.time()
    # 15 sessions with persisted placement_dir (must trigger 0 norm_path calls).
    for i in range(15):
        d = tmp_path / f"persisted-{i}"
        d.mkdir()
        t = SpawnTarget(type="local", cwd=str(d), explicit_cwd=True)
        tmp_db.create_session(
            f"persisted-{i}", f"p{i}", None, str(d), "local", "stopped", now,
            target_json=t.to_json(),
            placement_explicit_dir=norm_path(str(d)),
        )
    # 2 active/stopped legacy rows without placement_dir (scanned ONCE then cached).
    for i in range(2):
        d = tmp_path / f"legacy-live-{i}"
        d.mkdir()
        t = SpawnTarget(type="local", cwd=str(d), explicit_cwd=True)
        tmp_db.create_session(
            f"legacy-live-{i}", f"l{i}", None, str(d), "local", "stopped", now,
            target_json=t.to_json(), config_json=None,
        )
    # 3 ended/superseded legacy rows (must be excluded from SQL query altogether).
    for i in range(3):
        d = tmp_path / f"legacy-ended-{i}"
        d.mkdir()
        t = SpawnTarget(type="local", cwd=str(d), explicit_cwd=True)
        tmp_db.create_session(
            f"legacy-ended-{i}", f"e{i}", None, str(d), "local", "ended", now,
            target_json=t.to_json(), config_json=None,
        )

    manager = SessionManager(tmp_db)
    fresh_dir = tmp_path / "fresh-check-target"
    fresh_dir.mkdir()
    fresh_target = SpawnTarget(type="local", cwd=str(fresh_dir), explicit_cwd=True)

    calls: list[str] = []
    real_norm = pa.norm_path

    def _counting_norm(raw: str | None) -> str | None:
        if raw:
            calls.append(raw)
        return real_norm(raw)

    monkeypatch.setattr(pa, "norm_path", _counting_norm)

    # First pass scans only fresh_dir + the 2 uncached legacy rows (NOT the 15 persisted or 3 ended).
    pa.check_placement_before_start(manager, fresh_target)
    first_calls = list(calls)
    assert not any("persisted-" in c for c in first_calls), first_calls
    assert not any("legacy-ended-" in c for c in first_calls), first_calls
    assert any("legacy-live-" in c for c in first_calls), first_calls

    # Second pass hits the cache -> 0 legacy-live scans!
    calls.clear()
    pa.check_placement_before_start(manager, fresh_target)
    assert not any("legacy-live-" in c for c in calls), calls
    assert not any("persisted-" in c for c in calls), calls


def test_keyed_creation_restores_allocated_and_retries_after_directory_incumbent_ends(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-launch PlacementAdmissionError in workspace_creation restores allocated + releases gate for retry."""
    from agent_bridge import workspace_creation
    from agent_bridge.acquisition_contract import AcquisitionRefused

    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-incumbent", "native-keyed-ok"])
    wt_dir = tmp_path / "wt-keyed-retry"
    wt_dir.mkdir()
    manager = SessionManager(tmp_db)

    # Seed stopped directory-only incumbent at wt_dir (no worktree_id -> passes _sessionless check).
    async def _seed_incumbent() -> str:
        sess = await manager.start_session(
            SpawnTarget(type="local", cwd=str(wt_dir), explicit_cwd=True),
            agent_name=None,
        )
        await manager.stop_session(sess.session_id)
        return sess.session_id

    incumbent_id = asyncio.run(_seed_incumbent())

    ws_record = {
        "id": "wt-keyed-retry",
        "repo": "example",
        "path": str(wt_dir),
        "creation_nonce": "nonce-keyed-1",
        "status": "active",
        "session_count": 0,
        "sessions_indexed": True,
    }
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    monkeypatch.setattr(workspace_creation, "allocate_workspace", AsyncMock(return_value=ws_record))
    monkeypatch.setattr(workspace_creation, "_workspace", AsyncMock(return_value=(ws_record, None)))
    monkeypatch.setattr(workspace_creation, "worktree_command", AsyncMock(return_value={}))

    target = SpawnTarget(type="local", project="example", cwd=str(tmp_path), explicit_cwd=False)

    async def exercise() -> None:
        # 1. Keyed creation fails cleanly with AcquisitionRefused (409), NOT 500 or stuck preparing/gate.
        with pytest.raises(AcquisitionRefused) as refused:
            await workspace_creation.start(manager, target, key="key-retry-1")
        assert refused.value.code == "placement_assigned"
        assert refused.value.effect == "not_started"
        gates = tmp_db.execute_read(
            "SELECT * FROM acquisition_launch_gates WHERE worktree_id=?", ("wt-keyed-retry",),
        )
        assert gates == []
        emb = tmp_db.execute_read("SELECT state FROM workspace_embodiments")[0]
        assert emb["state"] == "allocated"

        # 2. End incumbent -> retry with the EXACT same creation key succeeds!
        await manager.end_session(incumbent_id)
        created, _meta = await workspace_creation.start(manager, target, key="key-retry-1")
        assert created.acp_session_id == "native-keyed-ok"

    asyncio.run(exercise())











