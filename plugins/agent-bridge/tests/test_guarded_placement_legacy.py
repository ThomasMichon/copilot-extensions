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

        handoff_task = asyncio.create_task(
            manager.handoff_session(pred.session_id, seed_text="brief"),
        )
        await asyncio.wait_for(successor_starting.wait(), timeout=5.0)

        # Concurrent stop commits for the predecessor while successor is STILL STARTING!
        stop_flag = True
        await manager.stop_session(pred.session_id)
        assert pred.status == SessionStatus.STOPPED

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
    assert tmp_db.get_worktree_ownership("wt-atomic-succ")["session_id"] == "pred-a"




