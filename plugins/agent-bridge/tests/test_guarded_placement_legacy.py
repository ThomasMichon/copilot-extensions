"""Regression tests for legacy pre-upgrade placement and anchor custody shapes."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from agent_bridge.db import Database
from agent_bridge.placement_admission import PlacementAdmissionError, norm_path
from agent_bridge.placement_resume import prepare_managed_session_canonical_dirs
from agent_bridge.runtime_custody import RuntimeInstallation, RuntimeProducer
from agent_bridge.transport import SpawnTarget


@pytest.fixture(autouse=True)
def _stub_host_worktree_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent any stop/handoff test in this module from invoking host agent-worktrees cleanup."""
    from unittest.mock import AsyncMock

    monkeypatch.setattr("agent_bridge.session_lifecycle._cleanup_worktree", AsyncMock())
    monkeypatch.setattr("agent_bridge.session_manager._cleanup_worktree", AsyncMock())


@pytest.mark.parametrize("break_glass", ["direct-anchor", "additional-anchor"])
@pytest.mark.parametrize("legacy_state", ["ended", "stopped-superseded"])
def test_legacy_subdir_anchor_custody_blocks_both_break_glass_scopes(
    tmp_path: Path, tmp_db: Database, break_glass: str, legacy_state: str,
) -> None:
    """Ended or stopped-superseded legacy subdir/symlink predecessors still block anchor break-glass."""
    anchor_root = tmp_path / "anchor-repo"
    subdir = anchor_root / "nested" / "pkg"
    subdir.mkdir(parents=True)
    subprocess.run(["git", "init", str(anchor_root)], check=True, capture_output=True)

    now = time.time()
    legacy_target = SpawnTarget(type="local", cwd=str(subdir), explicit_cwd=True)
    status = "ended" if legacy_state == "ended" else "stopped"
    successor_id = "later-session" if legacy_state == "stopped-superseded" else None
    owner = RuntimeInstallation(
        "installation-legacy", "source-legacy", str(tmp_db.db_path.parent), str(tmp_db.db_path.absolute()),
    )
    epoch = tmp_db.initialize_runtime_epoch(owner)
    admission = tmp_db.enroll_runtime_producer(
        owner, epoch.epoch, RuntimeProducer("frontend-legacy", 222, "native-birth-legacy"),
    )
    tmp_db.execute_write(
        "INSERT INTO sessions "
        "(id, name, agent_name, target_dir, target_type, target_json, config_json, "
        "status, successor_id, runtime_custody_json, created_at, updated_at) "
        "VALUES (?, ?, NULL, ?, 'local', ?, NULL, ?, ?, ?, ?, ?)",
        (
            "legacy-anchor-pred", "legacy-anchor-pred", str(subdir),
            legacy_target.to_json(), status, successor_id, admission.document(), now, now,
        ),
    )

    overrides = prepare_managed_session_canonical_dirs(tmp_db)
    anchor_key = norm_path(str(anchor_root))
    assert anchor_key is not None
    assert "legacy-anchor-pred" in overrides
    assert anchor_key in overrides["legacy-anchor-pred"]

    with pytest.raises(PlacementAdmissionError) as refused:
        tmp_db.create_session(
            "new-anchor-session", "new-anchor-session", "anchor-repo",
            str(anchor_root), "local", "starting", now,
            target_json=SpawnTarget(
                type="local", cwd=str(anchor_root), project="anchor-repo",
                worktree_id="anchor-repo@anchor", explicit_cwd=True,
            ).to_json(),
            placement_worktree_id="anchor-repo@anchor",
            placement_anchor_dir=anchor_key,
            allow_additional_anchor=(break_glass == "additional-anchor"),
        )
    assert refused.value.code == "anchor_custody_held"
    assert refused.value.detail()["existing_session_id"] == "legacy-anchor-pred"


def test_anchor_lookup_filters_remote_agent_configs_and_preserves_local_anchor(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Real AgentConfig entries without a `type` field must filter remote SSH/command targets."""
    from types import SimpleNamespace

    from agent_bridge.agent_registry_common import AgentConfig
    from agent_bridge.placement_admission import check_placement_before_start
    from agent_bridge.session_manager import SessionManager

    local_dir = tmp_path / "shared-path"
    local_dir.mkdir()
    loopback_dir = tmp_path / "loopback-anchor"
    loopback_dir.mkdir()

    # 1. Remote-only SSH AgentConfig at the same path must NOT block a local create.
    remote_only_cfg = AgentConfig(
        name="remote-repo",
        host="remote-box",
        cwd=str(local_dir),
        project="remote-repo",
        supports_worktrees=True,
    )
    remote_only_resolver = SimpleNamespace(
        agents={"remote-repo": remote_only_cfg},
        inventory_sources={},
        _is_local_loopback_agent=lambda cfg: cfg.host == "this-box",
    )
    manager = SessionManager(tmp_db)
    manager._resolver = remote_only_resolver
    check_placement_before_start(
        manager,
        SpawnTarget(type="local", cwd=str(local_dir), explicit_cwd=True),
    )

    # 2. Overlapping remote (supports_worktrees=False) and command entries listed BEFORE
    #    a genuine local anchor (supports_worktrees=True) must NOT mask the local anchor.
    remote_shadow_cfg = AgentConfig(
        name="remote-shadow",
        host="remote-box",
        cwd=str(local_dir),
        project="shared-repo",
        supports_worktrees=False,
    )
    command_shadow_cfg = AgentConfig(
        name="cmd-shadow",
        spawn_command=["docker", "exec", "ctr"],
        cwd=str(local_dir),
        project="shared-repo",
        supports_worktrees=False,
    )
    local_anchor_cfg = AgentConfig(
        name="local-anchor",
        host=None,
        cwd=str(local_dir),
        project="shared-repo",
        supports_worktrees=True,
    )
    loopback_anchor_cfg = AgentConfig(
        name="loopback-anchor",
        host="this-box",
        cwd=str(loopback_dir),
        project="loopback-repo",
        supports_worktrees=True,
    )
    overlap_resolver = SimpleNamespace(
        agents={
            "remote-shadow": remote_shadow_cfg,
            "cmd-shadow": command_shadow_cfg,
            "local-anchor": local_anchor_cfg,
            "loopback-anchor": loopback_anchor_cfg,
        },
        inventory_sources={},
        _is_local_loopback_agent=lambda cfg: cfg.host == "this-box",
    )
    manager_overlap = SessionManager(tmp_db)
    manager_overlap._resolver = overlap_resolver
    with pytest.raises(PlacementAdmissionError) as refused_local:
        check_placement_before_start(
            manager_overlap,
            SpawnTarget(type="local", cwd=str(local_dir), explicit_cwd=True),
        )
    assert refused_local.value.code == "anchor_direct_requires_break_glass"

    # 3. Loopback host AgentConfig (where _is_local_loopback_agent returns True) IS local.
    with pytest.raises(PlacementAdmissionError) as refused_loopback:
        check_placement_before_start(
            manager_overlap,
            SpawnTarget(type="local", cwd=str(loopback_dir), explicit_cwd=True),
        )
    assert refused_loopback.value.code == "anchor_direct_requires_break_glass"


def test_wsl_execution_space_treats_windows_host_key_as_foreign(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On workstation-wsl (OS hostname workstation), workstation registrations stay foreign."""
    from types import SimpleNamespace

    from agent_bridge.placement_admission import check_placement_before_start, is_local_machine_name
    from agent_bridge.session_manager import SessionManager

    monkeypatch.setattr("agent_bridge.placement_admission.socket.gethostname", lambda: "workstation")
    wt_dir = tmp_path / "shared-wt"
    wt_dir.mkdir()
    now = time.time()

    resolver = SimpleNamespace(
        _local_machine=SimpleNamespace(key="workstation-wsl"),
        machines={
            "workstation": SimpleNamespace(key="workstation"),
            "workstation-wsl": SimpleNamespace(key="workstation-wsl"),
        },
        agents={},
    )
    manager = SessionManager(tmp_db)
    manager.set_resolver(resolver)

    assert is_local_machine_name("workstation-wsl", "workstation-wsl", foreign_machines={"workstation"}) is True
    assert is_local_machine_name("workstation", "workstation-wsl", foreign_machines={"workstation"}) is False
    assert is_local_machine_name("workstation", "workstation-wsl") is False

    # 1. Fresh Windows registration on matching worktree_id must NOT block WSL placement.
    assert tmp_db.register_live_session(
        session_id="win-fresh",
        machine="workstation",
        worktree_id="wt-shared",
        repo="example",
        branch="main",
        cwd=str(wt_dir),
        pid=8001,
        role="worker",
        now=now,
    ) == "live"
    check_placement_before_start(
        manager,
        SpawnTarget(
            type="local", cwd=str(wt_dir), project="example",
            worktree_id="wt-shared", explicit_cwd=True,
        ),
    )

    # 2. Stale Windows registration on matching worktree_id must NOT be fenced taken-over by WSL create.
    stale_ts = now - 3600
    assert tmp_db.register_live_session(
        session_id="win-stale",
        machine="workstation",
        worktree_id="wt-stale-shared",
        repo="example",
        branch="main",
        cwd=str(wt_dir),
        pid=8002,
        role="worker",
        now=stale_ts,
    ) == "live"
    tmp_db.create_session(
        "wsl-managed", "wsl-managed", "example", str(wt_dir), "local", "starting", now,
        target_json=SpawnTarget(
            type="local", cwd=str(wt_dir), project="example",
            worktree_id="wt-stale-shared", explicit_cwd=True,
        ).to_json(),
        placement_worktree_id="wt-stale-shared",
        placement_explicit_dir=norm_path(str(wt_dir)),
        local_machine="workstation-wsl",
    )
    stale_row = tmp_db.execute_read(
        "SELECT status FROM live_sessions WHERE session_id='win-stale'",
    )[0]
    assert stale_row["status"] == "live"


def test_stop_predecessor_during_handoff_keeps_placement_reserved_until_successor_retires(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stopping a predecessor while its handoff successor is STARTING must not admit CLI registration."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agent_bridge.placement_admission import local_machine_key
    from agent_bridge.session_manager import SessionManager
    from agent_bridge.session_status import SessionStatus
    from test_guarded_placement_admission import _patch_fake_local_spawn

    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-stop-a", "native-stop-b"])
    stop_flag = False
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_session_hosting",
        AsyncMock(return_value=SimpleNamespace(changed=lambda _m: stop_flag)),
    )
    wt_dir = tmp_path / "wt-stop-during-handoff"
    wt_dir.mkdir()
    manager = SessionManager(tmp_db)
    target = SpawnTarget(
        type="local", cwd=str(wt_dir), project="example",
        worktree_id="wt-stop-handoff", explicit_cwd=True,
    )

    async def exercise() -> None:
        nonlocal stop_flag
        pred = await manager.start_session(target, agent_name="example")
        assert pred.status == SessionStatus.IDLE

        orig_connect = SessionManager._connect_via_session_host
        successor_starting = asyncio.Event()
        allow_successor_finish = asyncio.Event()
        calls = 0

        async def _gated_connect(self: SessionManager, t: SpawnTarget, **kw: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                successor_starting.set()
                await allow_successor_finish.wait()
            return await orig_connect(self, t, **kw)

        monkeypatch.setattr(SessionManager, "_connect_via_session_host", _gated_connect)

        async def _run_handoff() -> Any:
            return await manager.handoff_session(pred.session_id, seed_text="brief")

        handoff_task: asyncio.Task[Any] = asyncio.create_task(_run_handoff())
        await asyncio.wait_for(successor_starting.wait(), timeout=5.0)

        # Concurrent stop commits for the predecessor while successor is STILL STARTING!
        stop_flag = True
        await manager.stop_session(pred.session_id)
        assert pred.status.value == SessionStatus.STOPPED.value

        # Placement MUST remain reserved against CLI registration (both worktree and dir).
        cli_during = tmp_db.register_live_session(
            session_id="cli-during-stop-handoff",
            machine=local_machine_key(),
            worktree_id="wt-stop-handoff",
            repo="example",
            branch="main",
            cwd=str(wt_dir),
            pid=9101,
            role="worker",
            now=time.time(),
        )
        assert cli_during == "reserved"

        cli_dir_during = tmp_db.register_live_session(
            session_id="cli-dir-during-stop-handoff",
            machine=local_machine_key(),
            worktree_id=None,
            repo="example",
            branch="main",
            cwd=str(wt_dir),
            pid=9102,
            role="worker",
            now=time.time(),
        )
        assert cli_dir_during == "reserved"

        # Let successor finish starting; handoff sees stop_arrived and retires successor.
        allow_successor_finish.set()
        with pytest.raises(RuntimeError, match="stop was requested"):
            await handoff_task

        # Once successor is retired and predecessor is stopped, CLI registration is admitted.
        cli_after = tmp_db.register_live_session(
            session_id="cli-after-retire",
            machine=local_machine_key(),
            worktree_id="wt-stop-handoff",
            repo="example",
            branch="main",
            cwd=str(wt_dir),
            pid=9103,
            role="worker",
            now=time.time(),
        )
        assert cli_after == "live"

    asyncio.run(exercise())


def test_nonlocal_anchor_request_rejected_before_target_activation(
    tmp_db: Database,
) -> None:
    """POST /api/v1/sessions for codespace:<stopped> --anchor rejects 409 with zero activation calls."""
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from agent_bridge.routes import sessions as sessions_route
    from agent_bridge.session_manager import SessionManager

    resolve_calls: list[dict[str, Any]] = []

    async def _forbid_resolve(*args: Any, **kwargs: Any) -> Any:
        resolve_calls.append({"args": args, "kwargs": kwargs})
        raise AssertionError("resolve_async/activation must not run for nonlocal anchor requests")

    resolver = SimpleNamespace(
        agents={},
        _parse_namespaced_agent=lambda name: ("codespace", name.split(":", 1)[1])
        if name.startswith("codespace:") else None,
        resolve_async=_forbid_resolve,
    )
    app = FastAPI()
    app.state.session_manager = SessionManager(tmp_db)
    app.state.resolver = resolver
    app.state.ready = True
    app.include_router(sessions_route.router)

    with TestClient(app) as api:
        resp = api.post(
            "/api/v1/sessions",
            json={
                "agent": "codespace:stopped-venue",
                "anchor_direct": True,
                "anchor_break_glass": "direct-anchor",
            },
        )
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "anchor_eligibility_refused"
    assert resolve_calls == []


def test_foreign_execution_space_registration_and_heartbeat_order_independent_with_local_starting_anchor(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local STARTING example@anchor reservation admits foreign registrations & ID-only heartbeats in both orders."""
    from types import SimpleNamespace

    from agent_bridge.session_manager import SessionManager

    monkeypatch.setattr("agent_bridge.placement_admission.socket.gethostname", lambda: "workstation")
    anchor_a = tmp_path / "anchor-a"
    anchor_b = tmp_path / "anchor-b"
    anchor_a.mkdir()
    anchor_b.mkdir()
    now = time.time()

    resolver = SimpleNamespace(
        _local_machine=SimpleNamespace(key="workstation-wsl"),
        machines={
            "workstation": SimpleNamespace(key="workstation"),
            "workstation-wsl": SimpleNamespace(key="workstation-wsl"),
        },
        agents={},
    )
    manager = SessionManager(tmp_db)
    manager.set_resolver(resolver)

    # Order 1: Local STARTING reservation commits FIRST -> foreign registration + ID-only heartbeat succeed!
    tmp_db.create_session(
        "wsl-anchor-1", "wsl-anchor-1", "example", str(anchor_a), "local", "starting", now,
        target_json=SpawnTarget(
            type="local", cwd=str(anchor_a), project="example",
            worktree_id="example@anchor", explicit_cwd=True,
        ).to_json(),
        placement_worktree_id="example@anchor",
        placement_anchor_dir=norm_path(str(anchor_a)),
        local_machine="workstation-wsl",
    )
    assert tmp_db.register_live_session(
        session_id="win-anchor-cli-1",
        machine="workstation",
        worktree_id="example@anchor",
        repo="example",
        branch="main",
        cwd=str(anchor_a),
        pid=9201,
        role="worker",
        now=now + 1,
    ) == "live"
    # ID-only heartbeat from foreign registration succeeds and preserves foreign metadata!
    assert tmp_db.register_live_session(
        session_id="win-anchor-cli-1",
        machine=None,
        worktree_id=None,
        repo=None,
        branch=None,
        cwd=None,
        pid=9201,
        role=None,
        now=now + 2,
    ) == "live"
    row1 = tmp_db.get_live_session("win-anchor-cli-1")
    assert row1 is not None
    assert (row1["machine"], row1["worktree_id"], row1["repo"]) == (
        "workstation", "example@anchor", "example",
    )

    # Order 2: Foreign registration commits FIRST -> local STARTING reservation succeeds, then ID-only heartbeat succeeds!
    assert tmp_db.register_live_session(
        session_id="win-anchor-cli-2",
        machine="workstation",
        worktree_id="other@anchor",
        repo="other",
        branch="main",
        cwd=str(anchor_b),
        pid=9202,
        role="worker",
        now=now,
    ) == "live"
    tmp_db.create_session(
        "wsl-anchor-2", "wsl-anchor-2", "other", str(anchor_b), "local", "starting", now + 1,
        target_json=SpawnTarget(
            type="local", cwd=str(anchor_b), project="other",
            worktree_id="other@anchor", explicit_cwd=True,
        ).to_json(),
        placement_worktree_id="other@anchor",
        placement_anchor_dir=norm_path(str(anchor_b)),
        local_machine="workstation-wsl",
    )
    assert tmp_db.register_live_session(
        session_id="win-anchor-cli-2",
        machine=None,
        worktree_id=None,
        repo=None,
        branch=None,
        cwd=None,
        pid=9202,
        role=None,
        now=now + 2,
    ) == "live"
    row2 = tmp_db.get_live_session("win-anchor-cli-2")
    assert row2 is not None
    assert (row2["machine"], row2["worktree_id"], row2["repo"]) == (
        "workstation", "other@anchor", "other",
    )


def test_link_succession_commits_links_marker_and_ownership_atomically(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """If ownership transfer fails during link_succession, placement_replaces and links roll back together."""
    import json as _json
    import sqlite3

    wt_dir = tmp_path / "wt-atomic-succ"
    wt_dir.mkdir()
    now = time.time()
    target = SpawnTarget(
        type="local", cwd=str(wt_dir), project="example",
        worktree_id="wt-atomic-succ", explicit_cwd=True,
    )
    tmp_db.create_session(
        "pred-a", "pred-a", "example", str(wt_dir), "local", "idle", now,
        target_json=target.to_json(),
        placement_worktree_id="wt-atomic-succ",
        placement_explicit_dir=norm_path(str(wt_dir)),
    )
    tmp_db.create_session(
        "succ-b", "succ-b", "example", str(wt_dir), "local", "starting", now + 1,
        target_json=target.to_json(),
        placement_worktree_id="wt-atomic-succ",
        placement_explicit_dir=norm_path(str(wt_dir)),
        exclude_session_ids=("pred-a",),
    )
    tmp_db.execute_write(
        "CREATE TRIGGER fail_ownership_transfer BEFORE UPDATE ON worktree_ownership "
        "BEGIN SELECT RAISE(ABORT, 'injected ownership transfer failure'); END",
    )
    with pytest.raises(sqlite3.IntegrityError, match="injected ownership transfer failure"):
        tmp_db.link_succession("pred-a", "succ-b", now + 2)

    pred_row = tmp_db.get_session("pred-a")
    succ_row = tmp_db.get_session("succ-b")
    assert pred_row is not None and pred_row["successor_id"] is None
    assert succ_row is not None and succ_row["predecessor_id"] is None
    assert _json.loads(succ_row["config_json"]).get("placement_replaces") == ["pred-a"]
    owner_row = tmp_db.get_worktree_ownership("wt-atomic-succ")
    assert owner_row is not None and owner_row["session_id"] == "pred-a"


def test_active_anchor_head_with_pending_handoff_blocks_additional_anchor(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An active anchor head alongside pending_handoffs rejects additional-anchor as worktree_head_pending."""
    import json as _json
    from types import SimpleNamespace
    from fastapi import HTTPException

    from agent_bridge.agent_registry_common import AgentConfig
    from agent_bridge.placement_admission import enforce_anchor_policy
    from agent_bridge.routes.sessions import _enforce_worktree_head_guard
    from agent_bridge.session_manager import SessionManager
    from agent_bridge.session_start_models import StartSessionRequest
    from agent_bridge.worktree_head import parse_head_payload

    anchor_dir = tmp_path / "pending-anchor"
    anchor_dir.mkdir()
    parsed = parse_head_payload(_json.dumps({
        "active": True,
        "occupied": True,
        "head_session": "native-head-1",
        "state": "active",
        "tracked": True,
        "pending_handoffs": [{"id": "h1"}],
    }))
    assert parsed.active is True
    assert parsed.pending_handoff is True
    monkeypatch.setattr("agent_bridge.worktree_head.resolve_head", lambda _wid: parsed)

    cfg = AgentConfig(
        name="example", cwd=str(anchor_dir), project="example", supports_worktrees=True,
    )
    resolver = SimpleNamespace(agents={"example": cfg}, inventory_sources={})
    mgr = SessionManager(tmp_db)
    target = SpawnTarget(
        type="local", cwd=str(anchor_dir), project="example",
        worktree_id="example@anchor", explicit_cwd=True,
    )
    with pytest.raises(PlacementAdmissionError) as refused:
        enforce_anchor_policy(
            StartSessionRequest(
                agent="example", worktree_id="example@anchor",
                anchor_direct=True, anchor_break_glass="additional-anchor",
            ),
            target, resolver, mgr, agent_name="example",
        )
    assert refused.value.code == "worktree_head_pending"

    with pytest.raises(HTTPException) as http_refused:
        _enforce_worktree_head_guard("example@anchor", mgr, allow_active_anchor=True)
    assert http_refused.value.status_code == 409
    detail = http_refused.value.detail
    assert isinstance(detail, dict) and detail.get("reason") == "worktree_head_pending"


def test_repeated_unchanged_heartbeats_reuse_canonical_cwd_without_fs_walks(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated heartbeats with unchanged cwd perform zero extra canonical_placement_dir walks."""
    from agent_bridge import placement_admission as pa

    wt_dir = tmp_path / "wt-hb-cache"
    wt_dir.mkdir()
    calls: list[str | None] = []
    real_canon = pa.canonical_placement_dir

    def _counting_canon(raw: str | None) -> str | None:
        calls.append(raw)
        return real_canon(raw)

    monkeypatch.setattr(pa, "canonical_placement_dir", _counting_canon)
    now = time.time()
    assert tmp_db.register_live_session(
        session_id="cli-hb-1", machine=pa.local_machine_key(), cwd=str(wt_dir),
        worktree_id="wt-hb-1", repo="example", branch="main", pid=9301, role="worker", now=now,
    ) == "live"
    assert len(calls) == 1

    # Repeated heartbeats within the 60s TTL cache reuse canonical_cwd (0 extra walks).
    for offset in (10.0, 20.0, 30.0, 40.0, 50.0):
        assert tmp_db.register_live_session(
            session_id="cli-hb-1", machine=pa.local_machine_key(), cwd=str(wt_dir),
            worktree_id="wt-hb-1", repo="example", branch="main", pid=9301, role="worker",
            now=now + offset,
        ) == "live"
    assert len(calls) == 1


def test_foreign_heartbeat_with_cwd_omitting_machine_not_blocked_by_local_dir_reservation(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Foreign registration heartbeating with cwd and machine=None must not be rejected by local dir lock."""
    from types import SimpleNamespace

    from agent_bridge.session_manager import SessionManager

    monkeypatch.setattr("agent_bridge.placement_admission.socket.gethostname", lambda: "workstation")
    shared_dir = tmp_path / "shared-dir-hb"
    shared_dir.mkdir()
    now = time.time()
    resolver = SimpleNamespace(
        _local_machine=SimpleNamespace(key="workstation-wsl"),
        machines={
            "workstation": SimpleNamespace(key="workstation"),
            "workstation-wsl": SimpleNamespace(key="workstation-wsl"),
        },
        agents={},
    )
    mgr = SessionManager(tmp_db)
    mgr.set_resolver(resolver)

    assert tmp_db.register_live_session(
        session_id="win-cli-hb", machine="workstation", cwd=str(shared_dir),
        worktree_id="wt-win-hb", repo="example", branch="main", pid=9401, role="worker", now=now,
    ) == "live"
    tmp_db.create_session(
        "wsl-dir-owner", "wsl-dir-owner", "example", str(shared_dir), "local", "running", now + 1,
        target_json=SpawnTarget(type="local", cwd=str(shared_dir), explicit_cwd=True).to_json(),
        placement_explicit_dir=norm_path(str(shared_dir)),
        local_machine="workstation-wsl",
    )
    # Heartbeat includes cwd but omits machine -> retained machine='workstation' is foreign -> admitted!
    assert tmp_db.register_live_session(
        session_id="win-cli-hb", machine=None, cwd=str(shared_dir),
        worktree_id=None, repo=None, branch=None, pid=9401, role=None, now=now + 2,
    ) == "live"
    row = tmp_db.get_live_session("win-cli-hb")
    assert row is not None and row["machine"] == "workstation"


def test_prepare_live_session_canonical_cwds_skips_foreign_and_caches_unchanged_local(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-lock live_sessions canonicalization skips foreign rows and caches unchanged local rows."""
    from agent_bridge import placement_admission as pa
    from agent_bridge.placement_resume import prepare_live_session_canonical_cwds

    local_dir = tmp_path / "local-migrated"
    foreign_dir = tmp_path / "foreign-migrated"
    local_dir.mkdir()
    foreign_dir.mkdir()
    now = time.time()
    tmp_db.execute_write(
        "INSERT INTO live_sessions (session_id, machine, cwd, canonical_cwd, status, registered_at, updated_at) "
        "VALUES (?, ?, ?, NULL, 'live', ?, ?), (?, ?, ?, NULL, 'live', ?, ?)",
        (
            "local-mig", "workstation-wsl", str(local_dir), now, now,
            "foreign-mig", "workstation", str(foreign_dir), now, now,
        ),
    )

    calls: list[str | None] = []
    real_canon = pa.canonical_placement_dir

    def _counting_canon(raw: str | None) -> str | None:
        calls.append(raw)
        return real_canon(raw)

    monkeypatch.setattr(pa, "canonical_placement_dir", _counting_canon)
    first = prepare_live_session_canonical_cwds(
        tmp_db, local_machine="workstation-wsl", foreign_machines=frozenset({"workstation"}),
    )
    assert "local-mig" in first and "foreign-mig" not in first
    assert calls == [str(local_dir)]

    second = prepare_live_session_canonical_cwds(
        tmp_db, local_machine="workstation-wsl", foreign_machines=frozenset({"workstation"}),
    )
    assert second == first
    assert len(calls) == 1


def test_direct_anchor_can_handoff_while_additional_anchor_remains_assigned(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Primary direct-anchor A can hand off while authorized additional-anchor B remains assigned."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agent_bridge.session_manager import SessionManager
    from test_guarded_placement_admission import _patch_fake_local_spawn

    _patch_fake_local_spawn(monkeypatch, acp_ids=["native-a1", "native-b1", "native-a2"])
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_session_hosting",
        AsyncMock(return_value=SimpleNamespace(changed=lambda _m: False)),
    )
    anchor_dir = tmp_path / "coresident-anchor"
    anchor_dir.mkdir()
    anchor_norm = norm_path(str(anchor_dir))
    assert anchor_norm is not None
    manager = SessionManager(tmp_db)
    target = SpawnTarget(
        type="local", cwd=str(anchor_dir), project="example",
        worktree_id="example@anchor", explicit_cwd=True,
    )

    async def exercise() -> None:
        sess_a = await manager.start_session(
            target, agent_name="example",
            placement_anchor_dir=anchor_norm, allow_additional_anchor=False,
        )
        sess_b = await manager.start_session(
            target, agent_name="example",
            placement_anchor_dir=anchor_norm, allow_additional_anchor=True,
        )
        # Handing off primary A succeeds while authorized additional-anchor B stays assigned!
        sess_a2 = await manager.handoff_session(sess_a.session_id, seed_text="brief-a2")
        assert sess_a2.acp_session_id == "native-a2"
        assert manager.get_session(sess_b.session_id, exact=True) is not None

        # Retained custody on B still blocks another handoff of A2!
        owner = RuntimeInstallation(
            "installation-co", "source-co", str(tmp_db.db_path.parent), str(tmp_db.db_path.absolute()),
        )
        epoch = tmp_db.initialize_runtime_epoch(owner)
        admission = tmp_db.enroll_runtime_producer(
            owner, epoch.epoch, RuntimeProducer("frontend-co", 333, "native-birth-co"),
        )
        tmp_db.execute_write(
            "INSERT INTO turns(session_id,turn_index,prompt,runtime_custody_json) VALUES (?,?,?,?)",
            (sess_b.session_id, 0, "held-b", admission.document()),
        )
        with pytest.raises(PlacementAdmissionError) as blocked:
            await manager.handoff_session(sess_a2.session_id, seed_text="blocked")
        assert blocked.value.code == "anchor_custody_held"

    asyncio.run(exercise())


def test_id_only_heartbeat_does_not_overwrite_concurrent_cwd_canonical_path(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ID-only heartbeat snapshotting cwd A must not overwrite a concurrently committed cwd B's canonical_cwd."""
    from agent_bridge import placement_admission as pa

    dir_a = tmp_path / "dir-a"
    dir_b = tmp_path / "dir-b"
    sub_b = dir_b / "nested"
    dir_a.mkdir()
    sub_b.mkdir(parents=True)
    subprocess.run(["git", "init", str(dir_b)], check=True, capture_output=True)
    now = time.time()
    host = pa.local_machine_key()
    assert tmp_db.register_live_session(
        session_id="cli-race", machine=host, cwd=str(dir_a),
        worktree_id="wt-race", repo="example", branch="main", pid=9501, role="worker", now=now,
    ) == "live"

    real_exec_read = tmp_db.execute_read
    mutated = False

    def _racy_read(sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
        nonlocal mutated
        rows = real_exec_read(sql, params)
        if not mutated and "SELECT cwd, canonical_cwd, machine, venue FROM live_sessions" in sql:
            mutated = True
            # Concurrent registration commits sub_b (with canonical root dir_b) after pre-read!
            tmp_db.execute_write(
                "UPDATE live_sessions SET cwd=?, canonical_cwd=? WHERE session_id='cli-race'",
                (str(sub_b), pa.canonical_placement_dir(str(sub_b))),
            )
        return rows

    monkeypatch.setattr(tmp_db, "execute_read", _racy_read)
    assert tmp_db.register_live_session(
        session_id="cli-race", machine=None, cwd=None,
        worktree_id=None, repo=None, branch=None, pid=9501, role=None, now=now + 5,
    ) == "live"
    row = tmp_db.get_live_session("cli-race")
    assert row is not None
    assert row["cwd"] == str(sub_b)
    assert row["canonical_cwd"] == pa.canonical_placement_dir(str(dir_b))


def test_additional_anchor_still_blocks_cli_registration_after_primary_stops_or_ends(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Stopping or ending primary A keeps anchor reserved against CLI registration while additional B is active."""
    from agent_bridge.placement_admission import local_machine_key

    anchor_dir = tmp_path / "anchor-add-res"
    anchor_dir.mkdir()
    anchor_norm = norm_path(str(anchor_dir))
    assert anchor_norm is not None
    now = time.time()
    host = local_machine_key()
    target = SpawnTarget(
        type="local", cwd=str(anchor_dir), project="example",
        worktree_id="example@anchor", explicit_cwd=True,
    )
    tmp_db.create_session(
        "primary-a", "primary-a", "example", str(anchor_dir), "local", "idle", now,
        target_json=target.to_json(),
        placement_worktree_id="example@anchor",
        placement_anchor_dir=anchor_norm,
        allow_additional_anchor=False,
    )
    tmp_db.create_session(
        "additional-b", "additional-b", "example", str(anchor_dir), "local", "idle", now + 1,
        target_json=target.to_json(),
        placement_worktree_id="example@anchor",
        placement_anchor_dir=anchor_norm,
        allow_additional_anchor=True,
    )

    # Stopping and releasing primary A must NOT allow CLI into additional B's occupied anchor!
    tmp_db.update_session_status("primary-a", "stopped", now + 2)
    tmp_db.release_worktree_ownership(session_id="primary-a")
    assert tmp_db.register_live_session(
        session_id="cli-blocked-after-stop", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9601, role="worker", now=now + 3,
    ) == "reserved"
    assert tmp_db.register_live_session(
        session_id="cli-dir-blocked-after-stop", machine=host, cwd=str(anchor_dir),
        worktree_id=None, repo="example", branch="main", pid=9602, role="worker", now=now + 3,
    ) == "reserved"

    # Deleting/ending primary A still keeps B blocking CLI registration.
    tmp_db.delete_session("primary-a", release_ownership=True)
    assert tmp_db.register_live_session(
        session_id="cli-blocked-after-end", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9603, role="worker", now=now + 4,
    ) == "reserved"

    # Once additional B stops, CLI registration is admitted.
    tmp_db.update_session_status("additional-b", "stopped", now + 5)
    assert tmp_db.register_live_session(
        session_id="cli-admitted-after-b-stops", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9604, role="worker", now=now + 6,
    ) == "live"


def test_ordinary_direct_anchor_insert_still_refused_when_sole_incumbent_is_additional_anchor(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Ordinary direct-anchor create_session (no predecessor exclusion) is refused beside an additional-anchor incumbent."""
    anchor_dir = tmp_path / "anchor-sole-add"
    anchor_dir.mkdir()
    anchor_norm = norm_path(str(anchor_dir))
    assert anchor_norm is not None
    now = time.time()
    target = SpawnTarget(
        type="local", cwd=str(anchor_dir), project="example",
        worktree_id="example@anchor", explicit_cwd=True,
    )
    tmp_db.create_session(
        "sole-additional", "sole-additional", "example", str(anchor_dir), "local", "idle", now,
        target_json=target.to_json(),
        placement_worktree_id="example@anchor",
        placement_anchor_dir=anchor_norm,
        allow_additional_anchor=True,
    )
    with pytest.raises(PlacementAdmissionError) as refused:
        tmp_db.create_session(
            "ordinary-direct", "ordinary-direct", "example", str(anchor_dir), "local", "starting", now + 1,
            target_json=target.to_json(),
            placement_worktree_id="example@anchor",
            placement_anchor_dir=anchor_norm,
            allow_additional_anchor=False,
        )
    assert refused.value.code in {"placement_assigned", "anchor_additional_requires_break_glass"}






