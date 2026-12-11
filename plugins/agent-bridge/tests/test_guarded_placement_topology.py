"""Regression tests for Core V2 keyed placement admission, singleton repos, and Git topology changes."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from agent_bridge.db import Database
from agent_bridge.models import RetentionConfig
from agent_bridge.placement_admission import (
    PlacementAdmissionError,
    check_placement_before_start,
    local_machine_key,
    norm_path,
    start_placement_kwargs,
)
from agent_bridge.session_manager import SessionManager
from agent_bridge.transport import SpawnTarget


@pytest.fixture(autouse=True)
def _stub_host_worktree_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent any test here from invoking host agent-worktrees cleanup."""
    monkeypatch.setattr("agent_bridge.session_lifecycle._cleanup_worktree", AsyncMock())
    monkeypatch.setattr("agent_bridge.session_manager._cleanup_worktree", AsyncMock())


def test_keyed_v2_http_creation_enforces_placement_admission_for_distinct_key_and_live_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Linux with Core V2 enabled, keyed HTTP creation blocks distinct-key and live-CLI directory conflicts."""
    from test_core_v2_routes import _make_v2_client

    dir_a = tmp_path / "v2-dir-a"
    dir_b = tmp_path / "v2-dir-b"
    dir_a.mkdir()
    dir_b.mkdir()
    client, facade, transport, _drivers = _make_v2_client(tmp_path, monkeypatch)
    try:
        # 1. Key k1 creates a v2 session in dir_a.
        req_k1 = {
            "creation_key": "key-alpha:1",
            "caller_id": "key-alpha:1",
            "target_dir": str(dir_a),
        }
        r1 = client.post("/api/v1/sessions/workspace-creations", json=req_k1)
        assert r1.status_code == 200, r1.text
        sid1 = r1.json()["session_id"]
        assert sid1.startswith("v2-")

        # Identical creation_key replay succeeds idempotently.
        r1_replay = client.post("/api/v1/sessions/workspace-creations", json=req_k1)
        assert r1_replay.status_code == 200, r1_replay.text
        assert r1_replay.json()["session_id"] == sid1
        assert r1_replay.json()["creation"]["replayed"] is True

        # 2. Distinct creation_key at the SAME already-assigned dir_a is refused 409 placement_assigned!
        r2 = client.post(
            "/api/v1/sessions/workspace-creations",
            json={
                "creation_key": "key-beta:1",
                "caller_id": "key-beta:1",
                "target_dir": str(dir_a),
            },
        )
        assert r2.status_code == 409, r2.text
        assert r2.json()["detail"]["code"] == "placement_assigned"
        assert transport.launch_calls == 1

        # 3. Live CLI registered at dir_b blocks keyed v2 HTTP creation at dir_b (409 placement_assigned)!
        db = facade._legacy_db()
        assert db is not None
        assert db.register_live_session(
            session_id="cli-dir-b",
            machine=local_machine_key(),
            cwd=str(dir_b),
            worktree_id=None,
            repo="example",
            branch="main",
            pid=9701,
            role="worker",
            now=time.time(),
        ) == "live"
        r3 = client.post(
            "/api/v1/sessions/workspace-creations",
            json={
                "creation_key": "key-gamma:1",
                "caller_id": "key-gamma:1",
                "target_dir": str(dir_b),
            },
        )
        assert r3.status_code == 409, r3.text
        assert r3.json()["detail"]["code"] == "placement_assigned"
        assert transport.launch_calls == 1
    finally:
        client.__exit__(None, None, None)


def test_base_singleton_repo_uses_prepared_local_cwd_for_atomic_admission_and_gc_retention(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Base/singleton repo resolution (worktree_id=None, prepared_local_cwd set) gets atomic admission & GC retention."""
    singleton_dir = tmp_path / "singleton-repo"
    singleton_dir.mkdir()
    now = time.time()
    old = now - 10 * 86400
    mgr = SessionManager(tmp_db, retention=RetentionConfig(max_age_hours=168.0, vacuum=False))
    target = SpawnTarget(type="local", project="singleton-repo", cwd=".", explicit_cwd=False)
    assert target.uses_worktree_owner is True
    assert target.worktree_id is None

    kwargs = start_placement_kwargs(
        mgr,
        target,
        prepared_local_cwd=str(singleton_dir),
        placement_anchor_dir=None,
        allow_additional_anchor=False,
        replace_session_id=None,
    )
    assert kwargs["placement_explicit_dir"] == norm_path(str(singleton_dir))

    tmp_db.create_session(
        "singleton-1", "singleton-1", "singleton-repo", str(singleton_dir), "local", "idle", old,
        target_json=target.to_json(),
        **kwargs,
    )
    # Concurrent create in the same prepared directory is refused atomically.
    with pytest.raises(PlacementAdmissionError) as dup_blocked:
        tmp_db.create_session(
            "singleton-2", "singleton-2", "singleton-repo", str(singleton_dir), "local", "starting", now,
            target_json=target.to_json(),
            **kwargs,
        )
    assert dup_blocked.value.code == "placement_assigned"

    # Concurrent local CLI registration in the singleton directory is refused while active.
    assert tmp_db.register_live_session(
        session_id="cli-singleton", machine=local_machine_key(), cwd=str(singleton_dir),
        worktree_id=None, repo="singleton-repo", branch="main", pid=9801, role="worker", now=now,
    ) == "reserved"

    # Stopping the session preserves its durable assignment across GC.
    tmp_db.update_session_status("singleton-1", "stopped", old)
    assert "singleton-1" not in tmp_db.gc_eligible_session_ids(["stopped", "ended"], now)
    assert "singleton-1" not in mgr.gc(now=now)["pruned"]


def test_post_start_git_init_at_ancestor_detected_for_managed_and_live_cli_incumbents(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Initializing a Git repo at /project after a managed or live CLI started in /project/src still blocks /project."""
    now = time.time()
    host = local_machine_key()

    # 1. Managed bridge started in proj1/src before git init proj1.
    proj1 = tmp_path / "proj-managed"
    src1 = proj1 / "src"
    src1.mkdir(parents=True)
    tmp_db.create_session(
        "mgr-sub-1", "mgr-sub-1", None, str(src1), "local", "idle", now,
        target_json=SpawnTarget(type="local", cwd=str(src1), explicit_cwd=True).to_json(),
        placement_explicit_dir=norm_path(str(src1)),
    )
    subprocess.run(["git", "init", str(proj1)], check=True, capture_output=True)
    mgr = SessionManager(tmp_db)
    with pytest.raises(PlacementAdmissionError) as mgr_blocked:
        check_placement_before_start(
            mgr, SpawnTarget(type="local", cwd=str(proj1), explicit_cwd=True),
        )
    assert mgr_blocked.value.code == "placement_assigned"
    assert mgr_blocked.value.detail()["existing_session_id"] == "mgr-sub-1"

    # 2. Live CLI registered in proj2/src before git init proj2 (persisted canonical_cwd = proj2/src).
    proj2 = tmp_path / "proj-cli"
    src2 = proj2 / "src"
    src2.mkdir(parents=True)
    assert tmp_db.register_live_session(
        session_id="cli-sub-2", machine=host, cwd=str(src2),
        worktree_id=None, repo=None, branch=None, pid=9902, role="worker", now=now,
    ) == "live"
    subprocess.run(["git", "init", str(proj2)], check=True, capture_output=True)
    with pytest.raises(PlacementAdmissionError) as cli_blocked:
        check_placement_before_start(
            mgr, SpawnTarget(type="local", cwd=str(proj2), explicit_cwd=True),
        )
    assert cli_blocked.value.code == "placement_assigned"
    assert cli_blocked.value.detail()["existing_session_id"] == "cli-sub-2"
