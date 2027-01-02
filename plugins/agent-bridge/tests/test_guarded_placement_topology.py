"""Regression tests for Core V2 keyed placement admission, singleton repos, and Git topology changes."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any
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


def test_core_v2_resume_restores_placement_reservation_both_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core V2 resume checks live CLI conflicts and restores directory reservation in both orders."""
    import asyncio
    from test_core_v2_routes import _make_v2_client

    dir_a = tmp_path / "v2-resume-a"
    dir_b = tmp_path / "v2-resume-b"
    dir_a.mkdir()
    dir_b.mkdir()
    host = local_machine_key()
    client, facade, _transport, _drivers = _make_v2_client(tmp_path, monkeypatch)
    try:
        db = facade._legacy_db()
        assert db is not None

        # Order A: stop v2 session -> CLI registers -> resume must refuse placement_assigned!
        ra = client.post(
            "/api/v1/sessions/workspace-creations",
            json={"creation_key": "k-res-a", "caller_id": "k-res-a", "target_dir": str(dir_a)},
        )
        assert ra.status_code == 200, ra.text
        sid_a = ra.json()["session_id"]
        asyncio.run(facade.stop_session(sid_a))
        assert db.register_live_session(
            session_id="cli-during-v2-stop-a", machine=host, cwd=str(dir_a),
            worktree_id=None, repo="example", branch="main", pid=9911, role="worker", now=time.time(),
        ) == "live"
        with pytest.raises(PlacementAdmissionError) as resume_blocked:
            asyncio.run(facade.resume_session(sid_a, drain=False))
        assert resume_blocked.value.code == "placement_assigned"

        # Order B: stop v2 session -> resume succeeds -> subsequent CLI registration is refused reserved!
        rb = client.post(
            "/api/v1/sessions/workspace-creations",
            json={"creation_key": "k-res-b", "caller_id": "k-res-b", "target_dir": str(dir_b)},
        )
        assert rb.status_code == 200, rb.text
        sid_b = rb.json()["session_id"]
        asyncio.run(facade.stop_session(sid_b))
        asyncio.run(facade.resume_session(sid_b, drain=False))
        assert db.register_live_session(
            session_id="cli-after-v2-resume-b", machine=host, cwd=str(dir_b),
            worktree_id=None, repo="example", branch="main", pid=9912, role="worker", now=time.time(),
        ) == "reserved"
    finally:
        client.__exit__(None, None, None)


def test_core_v2_keyed_failed_attachment_and_cancellation_retain_reservation_until_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed attachment or cancellation after Host launch retains placement reservation until explicit end."""
    import asyncio
    from test_core_v2_routes import _make_v2_client

    dir_fail = tmp_path / "v2-attach-fail"
    dir_cancel = tmp_path / "v2-cancel"
    dir_fail.mkdir()
    dir_cancel.mkdir()
    host = local_machine_key()
    client, facade, _transport, _drivers = _make_v2_client(tmp_path, monkeypatch)
    try:
        db = facade._legacy_db()
        assert db is not None

        # 1. Host launches, but driver attachment fails -> reservation stays held!
        async def _fail_connect(*_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("driver attach boom")

        monkeypatch.setattr(facade, "_connect_driver_if_supported", _fail_connect)
        with pytest.raises(RuntimeError, match="driver attach boom"):
            asyncio.run(
                facade.start_keyed_v2_session(
                    SpawnTarget(type="local", cwd=str(dir_fail), explicit_cwd=True),
                    creation_key="k-attach-fail",
                )
            )
        assert db.register_live_session(
            session_id="cli-after-attach-fail", machine=host, cwd=str(dir_fail),
            worktree_id=None, repo=None, branch=None, pid=9921, role="worker", now=time.time(),
        ) == "reserved"
        with pytest.raises(PlacementAdmissionError) as distinct_blocked:
            asyncio.run(
                facade.start_keyed_v2_session(
                    SpawnTarget(type="local", cwd=str(dir_fail), explicit_cwd=True),
                    creation_key="k-distinct-after-fail",
                )
            )
        assert distinct_blocked.value.code == "placement_assigned"

        # 2. Cancellation during start also retains reservation (never deleted on uncertain launch).
        async def _cancel_connect(*_a: Any, **_kw: Any) -> Any:
            raise asyncio.CancelledError()

        monkeypatch.setattr(facade, "_connect_driver_if_supported", _cancel_connect)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                facade.start_keyed_v2_session(
                    SpawnTarget(type="local", cwd=str(dir_cancel), explicit_cwd=True),
                    creation_key="k-cancel",
                )
            )
        assert db.register_live_session(
            session_id="cli-after-cancel", machine=host, cwd=str(dir_cancel),
            worktree_id=None, repo=None, branch=None, pid=9922, role="worker", now=time.time(),
        ) == "reserved"
    finally:
        client.__exit__(None, None, None)


def test_pre_upgrade_singleton_session_retained_by_gc_admitted_and_resumed_both_orders(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Pre-upgrade singleton/base-repo rows (project set, no worktree_id/explicit_cwd/placement_dir) keep full guards."""
    from agent_bridge.placement_resume import restore_placement_ownership_for_resume

    dir_a = tmp_path / "legacy-singleton-a"
    dir_b = tmp_path / "legacy-singleton-b"
    dir_a.mkdir()
    dir_b.mkdir()
    now = time.time()
    old = now - 10 * 86400
    host = local_machine_key()

    # Insert pre-upgrade singleton row: project set, worktree_id=None, explicit_cwd=False, config_json=None.
    for sid, d in (("leg-sing-a", dir_a), ("leg-sing-b", dir_b)):
        t = SpawnTarget(type="local", project="singleton-proj", cwd=str(d), explicit_cwd=False)
        assert t.uses_worktree_owner is True and t.worktree_id is None
        tmp_db.execute_write(
            "INSERT INTO sessions "
            "(id, name, agent_name, target_dir, target_type, target_json, config_json, "
            "status, created_at, updated_at) "
            "VALUES (?, ?, 'singleton-proj', ?, 'local', ?, NULL, 'stopped', ?, ?)",
            (sid, sid, str(d), t.to_json(), old, old),
        )

    # 1. Retained across GC and restart until explicit end.
    mgr = SessionManager(tmp_db, retention=RetentionConfig(max_age_hours=168.0, vacuum=False))
    assert "leg-sing-a" not in tmp_db.gc_eligible_session_ids(["stopped", "ended"], now)
    assert "leg-sing-a" not in mgr.gc(now=now)["pruned"]
    restarted = SessionManager(tmp_db, retention=RetentionConfig(max_age_hours=168.0, vacuum=False))
    assert restarted.get_session("leg-sing-a", exact=True) is not None

    # 2. Blocks new directory-targeted create at dir_a.
    with pytest.raises(PlacementAdmissionError) as dup_blocked:
        tmp_db.create_session(
            "dup-sing", "dup-sing", None, str(dir_a), "local", "starting", now,
            target_json=SpawnTarget(type="local", cwd=str(dir_a), explicit_cwd=True).to_json(),
            placement_explicit_dir=norm_path(str(dir_a)),
        )
    assert dup_blocked.value.code == "placement_assigned"

    # 3. Resume Order 1: live CLI registered at dir_a blocks resuming leg-sing-a.
    assert tmp_db.register_live_session(
        session_id="cli-sing-a", machine=host, cwd=str(dir_a),
        worktree_id=None, repo="singleton-proj", branch="main", pid=9931, role="worker", now=now,
    ) == "live"
    sess_a = restarted.get_session("leg-sing-a", exact=True)
    assert sess_a is not None
    with pytest.raises(PlacementAdmissionError) as res_blocked:
        restore_placement_ownership_for_resume(restarted, sess_a, now=now)
    assert res_blocked.value.code == "placement_assigned"

    # 4. Resume Order 2: resuming leg-sing-b restores dir reservation and blocks subsequent CLI at dir_b.
    sess_b = restarted.get_session("leg-sing-b", exact=True)
    assert sess_b is not None
    restore_placement_ownership_for_resume(restarted, sess_b, now=now)
    assert tmp_db.register_live_session(
        session_id="cli-sing-b", machine=host, cwd=str(dir_b),
        worktree_id=None, repo="singleton-proj", branch="main", pid=9932, role="worker", now=now,
    ) == "reserved"


def test_core_v2_implicit_send_resume_enforces_placement_both_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """State-gated Core V2 sends reject stopped sessions and explicit resume enforces CLI exclusion in both orders."""
    import asyncio
    from agent_bridge.session_prompts import SessionStoppedError
    from test_core_v2_routes import _make_v2_client

    dir_a = tmp_path / "v2-send-a"
    dir_b = tmp_path / "v2-send-b"
    dir_a.mkdir()
    dir_b.mkdir()
    host = local_machine_key()
    client, facade, _transport, _drivers = _make_v2_client(tmp_path, monkeypatch)
    try:
        db = facade._legacy_db()
        assert db is not None

        # Order A: stop -> CLI registers -> submit_prompt refuses SessionStoppedError and resume_session refuses placement_assigned!
        ra = client.post(
            "/api/v1/sessions/workspace-creations",
            json={"creation_key": "k-send-a", "caller_id": "k-send-a", "target_dir": str(dir_a)},
        )
        assert ra.status_code == 200, ra.text
        sid_a = ra.json()["session_id"]
        asyncio.run(facade.stop_session(sid_a))
        assert db.register_live_session(
            session_id="cli-send-a", machine=host, cwd=str(dir_a),
            worktree_id=None, repo="example", branch="main", pid=9941, role="worker", now=time.time(),
        ) == "live"
        with pytest.raises(SessionStoppedError):
            asyncio.run(facade.submit_prompt(sid_a, "hello"))
        with pytest.raises(PlacementAdmissionError) as blocked:
            asyncio.run(facade.resume_session(sid_a))
        assert blocked.value.code == "placement_assigned"

        # Order B: stop -> submit_or_queue_prompt refuses SessionStoppedError; explicit resume restores ownership -> CLI is refused reserved!
        rb = client.post(
            "/api/v1/sessions/workspace-creations",
            json={"creation_key": "k-send-b", "caller_id": "k-send-b", "target_dir": str(dir_b)},
        )
        assert rb.status_code == 200, rb.text
        sid_b = rb.json()["session_id"]
        asyncio.run(facade.stop_session(sid_b))
        with pytest.raises(SessionStoppedError):
            asyncio.run(facade.submit_or_queue_prompt(sid_b, "hello-b"))
        asyncio.run(facade.resume_session(sid_b))
        asyncio.run(facade.submit_or_queue_prompt(sid_b, "hello-b"))
        assert db.register_live_session(
            session_id="cli-send-b", machine=host, cwd=str(dir_b),
            worktree_id=None, repo="example", branch="main", pid=9942, role="worker", now=time.time(),
        ) == "reserved"
    finally:
        client.__exit__(None, None, None)


def test_core_v2_failed_resume_attachment_retains_reservation_when_host_launched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If actor.ensure() launches a Host during resume and driver attach fails, reservation stays held."""
    import asyncio
    from test_core_v2_routes import _make_v2_client

    dir_r = tmp_path / "v2-res-attach-fail"
    dir_r.mkdir()
    host = local_machine_key()
    client, facade, _transport, _drivers = _make_v2_client(tmp_path, monkeypatch)
    try:
        db = facade._legacy_db()
        assert db is not None
        r1 = client.post(
            "/api/v1/sessions/workspace-creations",
            json={"creation_key": "k-res-fail", "caller_id": "k-res-fail", "target_dir": str(dir_r)},
        )
        assert r1.status_code == 200, r1.text
        sid = r1.json()["session_id"]
        asyncio.run(facade.stop_session(sid))

        async def _fail_attach(*_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("resume driver attach boom")

        monkeypatch.setattr(facade, "_connect_driver_if_supported", _fail_attach)
        with pytest.raises(RuntimeError, match="resume driver attach boom"):
            asyncio.run(facade.resume_session(sid, drain=False))

        # Host was launched by actor.ensure() -> CLI registration MUST stay reserved!
        assert db.register_live_session(
            session_id="cli-after-res-fail", machine=host, cwd=str(dir_r),
            worktree_id=None, repo="example", branch="main", pid=9951, role="worker", now=time.time(),
        ) == "reserved"
    finally:
        client.__exit__(None, None, None)


def test_core_v2_repeated_prelaunch_hosting_refusal_cleans_up_shadow_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated prelaunch hosting-policy refusals on an existing key leave no stranded STARTING shadow row."""
    import asyncio
    from repository_policy import AgentHostingError
    from test_core_v2_routes import _make_v2_client

    dir_h = tmp_path / "v2-hosting-refused"
    dir_h.mkdir()
    client, facade, _transport, _drivers = _make_v2_client(tmp_path, monkeypatch)
    try:
        db = facade._legacy_db()
        assert db is not None
        refuse_flag = True
        orig_check = facade._check_hosting_policy

        async def _maybe_refuse(target_or_rec: Any, *, operation: str) -> None:
            if refuse_flag:
                raise AgentHostingError("refused by test")
            await orig_check(target_or_rec, operation=operation)

        monkeypatch.setattr(facade, "_check_hosting_policy", _maybe_refuse)
        target = SpawnTarget(type="local", cwd=str(dir_h), explicit_cwd=True)

        # First refusal (new key) and second refusal (existing key, no registry record) must both clean up!
        from agent_bridge.acquisition_contract import AcquisitionRefused

        for _ in range(2):
            with pytest.raises(AcquisitionRefused):
                asyncio.run(facade.start_keyed_v2_session(target, creation_key="k-host-refused"))

        # No stranded STARTING shadow row in DB; once hosting clears, a distinct key can create cleanly.
        assert db.execute_read("SELECT id FROM sessions WHERE target_dir=?", (str(dir_h),)) == []
        refuse_flag = False
        sess, _info = asyncio.run(
            facade.start_keyed_v2_session(target, creation_key="k-host-ok"),
        )
        assert sess.session_id.startswith("v2-")
    finally:
        client.__exit__(None, None, None)


def test_post_start_git_init_blocks_directory_only_cli_registration_at_root_and_subdir(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """After a managed bridge starts in /project/src and git init /project runs, CLI at /project or /project/src is reserved."""
    now = time.time()
    host = local_machine_key()
    proj = tmp_path / "proj-cli-after-git-init"
    src = proj / "src"
    src.mkdir(parents=True)

    # Managed bridge starts in proj/src BEFORE git init proj (reservation recorded as dir:.../proj/src).
    tmp_db.create_session(
        "mgr-pre-git", "mgr-pre-git", None, str(src), "local", "idle", now,
        target_json=SpawnTarget(type="local", cwd=str(src), explicit_cwd=True).to_json(),
        placement_explicit_dir=norm_path(str(src)),
    )
    subprocess.run(["git", "init", str(proj)], check=True, capture_output=True)

    # Directory-only CLI registration at /project AND at /project/src must both be refused as reserved!
    assert tmp_db.register_live_session(
        session_id="cli-at-root", machine=host, cwd=str(proj),
        worktree_id=None, repo=None, branch=None, pid=9961, role="worker", now=now + 1,
    ) == "reserved"
    assert tmp_db.register_live_session(
        session_id="cli-at-subdir", machine=host, cwd=str(src),
        worktree_id=None, repo=None, branch=None, pid=9962, role="worker", now=now + 1,
    ) == "reserved"

    # Once the managed bridge stops, CLI registration is admitted.
    tmp_db.update_session_status("mgr-pre-git", "stopped", now + 2)
    tmp_db.release_worktree_ownership(session_id="mgr-pre-git")
    assert tmp_db.register_live_session(
        session_id="cli-after-stop", machine=host, cwd=str(proj),
        worktree_id=None, repo=None, branch=None, pid=9963, role="worker", now=now + 3,
    ) == "live"


def test_resume_blocks_when_descendant_managed_session_shares_newly_initialized_git_root(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Stop A in /project -> start B in /project/src -> git init /project -> resume A is refused."""
    from agent_bridge.placement_resume import restore_placement_ownership_for_resume

    proj = tmp_path / "proj-res-topo"
    src = proj / "src"
    src.mkdir(parents=True)
    now = time.time()

    # 1. Start A in /project, then stop A and release its ownership.
    tmp_db.create_session(
        "sess-a", "sess-a", None, str(proj), "local", "idle", now,
        target_json=SpawnTarget(type="local", cwd=str(proj), explicit_cwd=True).to_json(),
        placement_explicit_dir=norm_path(str(proj)),
    )
    tmp_db.update_session_status("sess-a", "stopped", now + 1)
    tmp_db.release_worktree_ownership(session_id="sess-a")

    # 2. Start B in /project/src before git init /project (B holds dir:.../proj/src).
    tmp_db.create_session(
        "sess-b", "sess-b", None, str(src), "local", "idle", now + 2,
        target_json=SpawnTarget(type="local", cwd=str(src), explicit_cwd=True).to_json(),
        placement_explicit_dir=norm_path(str(src)),
    )

    # 3. Initialize Git at /project -> A and B now share checkout root /project!
    subprocess.run(["git", "init", str(proj)], check=True, capture_output=True)
    mgr = SessionManager(tmp_db)
    # Keep B active (SessionManager startup rehydration marks mock DB rows without a live PID stopped).
    tmp_db.update_session_status("sess-b", "idle", now + 2)
    sess_a = mgr.get_session("sess-a", exact=True)
    assert sess_a is not None
    with pytest.raises(PlacementAdmissionError) as blocked:
        restore_placement_ownership_for_resume(mgr, sess_a, now=now + 3)
    assert blocked.value.code == "placement_assigned"
    assert blocked.value.detail()["existing_session_id"] == "sess-b"


def test_repeated_heartbeats_above_nested_checkouts_cache_descendant_overlap_scans(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unchanged local heartbeats above independent nested checkouts do not repeat _dir_keys walks."""
    from agent_bridge import placement_admission as pa

    parent = tmp_path / "workspace-root"
    child1 = parent / "repo-one"
    child2 = parent / "repo-two"
    child1.mkdir(parents=True)
    child2.mkdir(parents=True)
    subprocess.run(["git", "init", str(child1)], check=True, capture_output=True)
    subprocess.run(["git", "init", str(child2)], check=True, capture_output=True)
    now = time.time()
    host = pa.local_machine_key()

    # Two active managed bridges in independent nested git checkouts beneath parent.
    for idx, child in enumerate((child1, child2), start=1):
        tmp_db.create_session(
            f"nested-{idx}", f"nested-{idx}", None, str(child), "local", "idle", now,
            target_json=SpawnTarget(type="local", cwd=str(child), explicit_cwd=True).to_json(),
            placement_explicit_dir=norm_path(str(child)),
        )

    dir_key_calls: list[str | None] = []
    real_dir_keys = pa._dir_keys

    def _counting_dir_keys(raw: str | None) -> frozenset[str]:
        dir_key_calls.append(raw)
        return real_dir_keys(raw)

    monkeypatch.setattr(pa, "_dir_keys", _counting_dir_keys)

    # First CLI registration at parent scans the 2 nested checkouts once.
    assert tmp_db.register_live_session(
        session_id="cli-parent", machine=host, cwd=str(parent),
        worktree_id=None, repo=None, branch=None, pid=9971, role="worker", now=now,
    ) == "live"
    assert len(dir_key_calls) == 2

    # Repeated unchanged heartbeats within TTL must hit the cache (0 additional _dir_keys walks).
    for offset in (10.0, 20.0, 30.0, 40.0):
        assert tmp_db.register_live_session(
            session_id="cli-parent", machine=host, cwd=str(parent),
            worktree_id=None, repo=None, branch=None, pid=9971, role="worker", now=now + offset,
        ) == "live"
    assert len(dir_key_calls) == 2


def test_existing_cli_heartbeat_refreshes_canonical_cwd_after_ancestor_git_init(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """CLI registered in /project/src refreshes canonical_cwd after TTL + git init /project and sees /project lock."""
    proj = tmp_path / "proj-hb-topo"
    src = proj / "src"
    src.mkdir(parents=True)
    now = time.time()
    host = local_machine_key()

    # 1. CLI registers in /project/src and managed bridge occupies /project BEFORE git init /project.
    assert tmp_db.register_live_session(
        session_id="cli-hb-topo", machine=host, cwd=str(src),
        worktree_id=None, repo=None, branch=None, pid=9981, role="worker", now=now,
    ) == "live"
    tmp_db.create_session(
        "mgr-root-topo", "mgr-root-topo", None, str(proj), "local", "idle", now + 1,
        target_json=SpawnTarget(type="local", cwd=str(proj), explicit_cwd=True).to_json(),
        placement_explicit_dir=norm_path(str(proj)),
    )

    # 2. Initialize Git at /project -> /project/src now shares checkout root /project!
    subprocess.run(["git", "init", str(proj)], check=True, capture_output=True)

    # 3. After the 60s TTL expires, an unchanged-cwd heartbeat refreshes canonical_cwd to /project -> reserved!
    assert tmp_db.register_live_session(
        session_id="cli-hb-topo", machine=host, cwd=str(src),
        worktree_id=None, repo=None, branch=None, pid=9981, role="worker", now=now + 65.0,
    ) == "reserved"


def test_primary_and_additional_anchor_can_each_resume_while_other_is_active(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Stopping primary A and resuming A while authorized additional B is active succeeds, and vice versa."""
    from agent_bridge.placement_resume import restore_placement_ownership_for_resume

    anchor_dir = tmp_path / "anchor-sym-resume"
    anchor_dir.mkdir()
    anchor_norm = norm_path(str(anchor_dir))
    assert anchor_norm is not None
    now = time.time()
    target = SpawnTarget(
        type="local", cwd=str(anchor_dir), project="example",
        worktree_id="example@anchor", explicit_cwd=True,
    )
    tmp_db.create_session(
        "anchor-primary", "anchor-primary", "example", str(anchor_dir), "local", "idle", now,
        target_json=target.to_json(),
        placement_worktree_id="example@anchor",
        placement_anchor_dir=anchor_norm,
        allow_additional_anchor=False,
    )
    tmp_db.create_session(
        "anchor-additional", "anchor-additional", "example", str(anchor_dir), "local", "idle", now + 1,
        target_json=target.to_json(),
        placement_worktree_id="example@anchor",
        placement_anchor_dir=anchor_norm,
        allow_additional_anchor=True,
    )
    mgr = SessionManager(tmp_db)
    sess_a = mgr.get_session("anchor-primary", exact=True)
    sess_b = mgr.get_session("anchor-additional", exact=True)
    assert sess_a is not None and sess_b is not None

    # Order 1: stop primary A while additional B is active -> resuming A succeeds!
    tmp_db.update_session_status("anchor-primary", "stopped", now + 2)
    tmp_db.release_worktree_ownership(session_id="anchor-primary")
    tmp_db.update_session_status("anchor-additional", "stopped", now + 2)
    held_additional = tmp_db.retain_worktree_for_exact_end("anchor-additional")
    with pytest.raises(PlacementAdmissionError) as pending:
        restore_placement_ownership_for_resume(mgr, sess_a, now=now + 3)
    assert pending.value.code == "worktree-retirement-pending"
    assert pending.value.detail()["existing_session_id"] == "anchor-additional"
    assert (tmp_db.get_session("anchor-primary") or {})["status"] == "stopped"
    assert tmp_db.exact_end_worktree_held("anchor-additional")
    tmp_db.withdraw_exact_end_worktree_hold("anchor-additional", held_additional)
    tmp_db.update_session_status("anchor-additional", "idle", now + 2)
    restore_placement_ownership_for_resume(mgr, sess_a, now=now + 3)

    # Order 2: stop additional B while primary A is active -> resuming B succeeds!
    tmp_db.update_session_status("anchor-primary", "stopped", now + 4)
    tmp_db.update_session_status("anchor-additional", "stopped", now + 4)
    held_primary = tmp_db.retain_worktree_for_exact_end("anchor-primary")
    with pytest.raises(PlacementAdmissionError) as pending:
        restore_placement_ownership_for_resume(mgr, sess_b, now=now + 5)
    assert pending.value.code == "worktree-retirement-pending"
    assert pending.value.detail()["existing_session_id"] == "anchor-primary"
    assert (tmp_db.get_session("anchor-additional") or {})["status"] == "stopped"
    assert tmp_db.exact_end_worktree_held("anchor-primary")
    tmp_db.withdraw_exact_end_worktree_hold("anchor-primary", held_primary)
    tmp_db.update_session_status("anchor-primary", "idle", now + 4)
    restore_placement_ownership_for_resume(mgr, sess_b, now=now + 5)

    # Unrelated active holder at the same directory still blocks resuming A!
    tmp_db.update_session_status("anchor-primary", "stopped", now + 6)
    tmp_db.release_worktree_ownership(session_id="anchor-primary")
    tmp_db.execute_write(
        "INSERT INTO sessions (id, name, target_dir, target_type, target_json, config_json, "
        "status, created_at, updated_at) VALUES ('unrelated-holder', 'u', ?, 'local', ?, NULL, 'idle', ?, ?)",
        (str(anchor_dir), SpawnTarget(type="local", cwd=str(anchor_dir), explicit_cwd=True).to_json(), now + 6, now + 6),
    )
    with pytest.raises(PlacementAdmissionError) as blocked:
        restore_placement_ownership_for_resume(mgr, sess_a, now=now + 7)
    assert blocked.value.code == "placement_assigned"
    assert blocked.value.detail()["existing_session_id"] == "unrelated-holder"


def test_core_v2_resync_enforces_placement_admission_and_restores_ownership_both_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core V2 resync_session checks CLI conflicts and restores directory ownership in both orders."""
    import asyncio
    from test_core_v2_routes import _make_v2_client

    dir_a = tmp_path / "v2-resync-a"
    dir_b = tmp_path / "v2-resync-b"
    dir_a.mkdir()
    dir_b.mkdir()
    host = local_machine_key()
    client, facade, _transport, _drivers = _make_v2_client(tmp_path, monkeypatch)
    try:
        db = facade._legacy_db()
        assert db is not None

        # Order A: stop A -> CLI registers in dir_a -> resync_session(A) refuses placement_assigned!
        ra = client.post(
            "/api/v1/sessions/workspace-creations",
            json={"creation_key": "k-sync-a", "caller_id": "k-sync-a", "target_dir": str(dir_a)},
        )
        assert ra.status_code == 200, ra.text
        sid_a = ra.json()["session_id"]
        asyncio.run(facade.stop_session(sid_a))
        assert db.register_live_session(
            session_id="cli-resync-a", machine=host, cwd=str(dir_a),
            worktree_id=None, repo="example", branch="main", pid=9991, role="worker", now=time.time(),
        ) == "live"
        with pytest.raises(PlacementAdmissionError) as blocked:
            asyncio.run(facade.resync_session(sid_a))
        assert blocked.value.code == "placement_assigned"

        # Order B: stop B -> resync_session(B) succeeds and restores ownership -> CLI is refused reserved!
        rb = client.post(
            "/api/v1/sessions/workspace-creations",
            json={"creation_key": "k-sync-b", "caller_id": "k-sync-b", "target_dir": str(dir_b)},
        )
        assert rb.status_code == 200, rb.text
        sid_b = rb.json()["session_id"]
        asyncio.run(facade.stop_session(sid_b))
        asyncio.run(facade.resync_session(sid_b))
        assert db.register_live_session(
            session_id="cli-resync-b", machine=host, cwd=str(dir_b),
            worktree_id=None, repo="example", branch="main", pid=9992, role="worker", now=time.time(),
        ) == "reserved"
    finally:
        client.__exit__(None, None, None)


def test_incumbent_cli_heartbeats_succeed_beside_additional_anchor_while_new_cli_refused(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """CLI registration -> additional-anchor creation -> incumbent CLI keeps heartbeating; new CLI refused."""
    anchor_dir = tmp_path / "anchor-cli-incumbent"
    anchor_dir.mkdir()
    anchor_norm = norm_path(str(anchor_dir))
    assert anchor_norm is not None
    now = time.time()
    host = local_machine_key()

    # 1. Incumbent CLI registers at the anchor.
    assert tmp_db.register_live_session(
        session_id="cli-incumbent", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9993, role="worker", now=now,
    ) == "live"

    # 2. Additional-anchor bridge is admitted beside the incumbent CLI.
    tmp_db.create_session(
        "add-bridge", "add-bridge", "example", str(anchor_dir), "local", "idle", now + 1,
        target_json=SpawnTarget(
            type="local", cwd=str(anchor_dir), project="example",
            worktree_id="example@anchor", explicit_cwd=True,
        ).to_json(),
        placement_worktree_id="example@anchor",
        placement_anchor_dir=anchor_norm,
        allow_additional_anchor=True,
    )

    # 3. Incumbent CLI's subsequent heartbeats (both with cwd and ID-only) MUST succeed!
    assert tmp_db.register_live_session(
        session_id="cli-incumbent", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9993, role="worker", now=now + 30,
    ) == "live"
    assert tmp_db.register_live_session(
        session_id="cli-incumbent", machine=None, cwd=None,
        worktree_id=None, repo=None, branch=None, pid=9993, role=None, now=now + 60,
    ) == "live"

    # 3b. Incumbent CLI demoted to 'wedged' OR 'expired' by the reaper MUST recover on returning heartbeats!
    tmp_db.execute_write("UPDATE live_sessions SET status='wedged' WHERE session_id='cli-incumbent'")
    assert tmp_db.register_live_session(
        session_id="cli-incumbent", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9993, role="worker", now=now + 90,
    ) == "live"
    tmp_db.execute_write("UPDATE live_sessions SET status='wedged' WHERE session_id='cli-incumbent'")
    assert tmp_db.register_live_session(
        session_id="cli-incumbent", machine=None, cwd=None,
        worktree_id=None, repo=None, branch=None, pid=9993, role=None, now=now + 120,
    ) == "live"
    tmp_db.execute_write("UPDATE live_sessions SET status='expired' WHERE session_id='cli-incumbent'")
    assert tmp_db.register_live_session(
        session_id="cli-incumbent", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9993, role="worker", now=now + 125,
    ) == "live"

    # 3b2. Same-process CLI rollover under a new resumed native ID inherits the incumbent exemption!
    tmp_db.execute_write(
        "UPDATE live_sessions SET cli_mode=1, process_started_at=? WHERE session_id='cli-incumbent'",
        (now - 5.0,),
    )
    assert tmp_db.register_live_session(
        session_id="cli-incumbent-resumed", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9993,
        role="worker", process_started_at=now - 5.0, now=now + 130,
    ) == "live"
    # Unrelated newcomer (different PID) is still refused even with process_started_at.
    assert tmp_db.register_live_session(
        session_id="cli-unrelated-pid", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9999,
        role="worker", process_started_at=now - 5.0, now=now + 131,
    ) == "reserved"

    # 3c. A taken-over incumbent stays refused even when registered before the additional anchor.
    tmp_db.execute_write("UPDATE live_sessions SET status='taken-over' WHERE session_id='cli-incumbent-resumed'")
    assert tmp_db.register_live_session(
        session_id="cli-incumbent-resumed", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9993, role="worker", now=now + 150,
    ) == "taken-over"

    # 4. A brand-new unrelated CLI registration at the same anchor is still refused as reserved!
    assert tmp_db.register_live_session(
        session_id="cli-newcomer", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9994, role="worker", now=now + 61,
    ) == "reserved"

    # 5. An older live CLI registered at a DIFFERENT directory cannot move into the occupied anchor!
    other_dir = tmp_path / "other-checkout"
    other_dir.mkdir()
    assert tmp_db.register_live_session(
        session_id="cli-older-elsewhere", machine=host, cwd=str(other_dir),
        worktree_id="wt-other", repo="example", branch="main", pid=9996, role="worker", now=now - 60,
    ) == "live"
    assert tmp_db.register_live_session(
        session_id="cli-older-elsewhere", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9996, role="worker", now=now + 160,
    ) == "reserved"


def test_expired_cli_heartbeat_with_unconcluded_head_blocks_replacement_while_orphan_permitted(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expired CLI heartbeat whose native Worktrees head is still active blocks replacement; orphaned head is allowed."""
    from fastapi import HTTPException
    from agent_bridge.routes.sessions import _enforce_worktree_head_guard
    from agent_bridge.worktree_head import HeadInfo

    wt_dir = tmp_path / "wt-expired-cli"
    wt_dir.mkdir()
    stale_ts = time.time() - 3600.0
    host = local_machine_key()

    assert tmp_db.register_live_session(
        session_id="cli-disconnected-1", machine=host, cwd=str(wt_dir),
        worktree_id="wt-exp-1", repo="example", branch="main", pid=9995, role="worker", now=stale_ts,
    ) == "live"
    tmp_db.execute_write("UPDATE live_sessions SET status='expired' WHERE session_id='cli-disconnected-1'")
    mgr = SessionManager(tmp_db)

    # 1. Native Worktrees head still points to the disconnected CLI -> BOTH head guard & preflight refuse!
    monkeypatch.setattr(
        "agent_bridge.worktree_head.resolve_head",
        lambda _wid: HeadInfo(
            active=True, occupied=True, head_session="cli-disconnected-1", state="active", tracked=True,
        ),
    )
    with pytest.raises(HTTPException) as head_blocked:
        _enforce_worktree_head_guard("wt-exp-1", mgr)
    assert head_blocked.value.status_code == 409

    with pytest.raises(PlacementAdmissionError) as preflight_blocked:
        check_placement_before_start(
            mgr,
            SpawnTarget(
                type="local", cwd=str(wt_dir), project="example",
                worktree_id="wt-exp-1", explicit_cwd=True,
            ),
        )
    assert preflight_blocked.value.code == "placement_assigned"
    assert preflight_blocked.value.detail()["existing_session_id"] == "cli-disconnected-1"

    # 1b. Directory-only creation (worktree_id=None) targeting the same checkout MUST also refuse!
    with pytest.raises(PlacementAdmissionError) as dir_only_blocked:
        check_placement_before_start(
            mgr,
            SpawnTarget(
                type="local", cwd=str(wt_dir), project=None,
                worktree_id=None, explicit_cwd=True,
            ),
        )
    assert dir_only_blocked.value.code == "placement_assigned"
    assert dir_only_blocked.value.detail()["existing_session_id"] == "cli-disconnected-1"
    assert dir_only_blocked.value.detail()["worktree_id"] == "wt-exp-1"

    # 1c. Directory-only creation MUST also refuse a pending-handoff-only head (active=False, occupied=True)!
    monkeypatch.setattr(
        "agent_bridge.worktree_head.resolve_head",
        lambda _wid: HeadInfo(
            active=False, occupied=True,
            head_session="cli-disconnected-1", state="pending-handoff", tracked=True,
        ),
    )
    with pytest.raises(PlacementAdmissionError) as pending_blocked:
        check_placement_before_start(
            mgr,
            SpawnTarget(
                type="local", cwd=str(wt_dir), project=None,
                worktree_id=None, explicit_cwd=True,
            ),
        )
    assert pending_blocked.value.code == "placement_assigned"
    assert pending_blocked.value.detail()["worktree_id"] == "wt-exp-1"

    # 1d. Cheap SQLite rejection for a FRESH live CLI must NOT invoke resolve_head() at all!
    head_calls: list[str] = []

    def _record_head_call(wid: str) -> HeadInfo:
        head_calls.append(wid)
        return HeadInfo(active=False, occupied=False, tracked=True)

    monkeypatch.setattr("agent_bridge.worktree_head.resolve_head", _record_head_call)
    fresh_dir = tmp_path / "wt-fresh-cli"
    fresh_dir.mkdir()
    assert tmp_db.register_live_session(
        session_id="cli-fresh-1", machine=host, cwd=str(fresh_dir),
        worktree_id="wt-fresh-1", repo="example", branch="main", pid=9997, role="worker", now=time.time(),
    ) == "live"
    with pytest.raises(PlacementAdmissionError) as fresh_blocked:
        check_placement_before_start(
            mgr,
            SpawnTarget(
                type="local", cwd=str(fresh_dir), project="example",
                worktree_id="wt-fresh-1", explicit_cwd=True,
            ),
        )
    assert fresh_blocked.value.code == "placement_assigned"
    assert head_calls == []

    # 2. Genuinely orphaned head (unknown to Bridge) is still permitted by the head guard.
    monkeypatch.setattr(
        "agent_bridge.worktree_head.resolve_head",
        lambda _wid: HeadInfo(
            active=True, occupied=True, head_session="never-known-orphan", state="active", tracked=True,
        ),
    )
    _enforce_worktree_head_guard("wt-exp-1", mgr)


@pytest.mark.asyncio
async def test_start_v2_session_guarded_tracks_same_key_siblings_and_cleans_up_cancelled_solo(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Shared pre-registration failure keeps sibling reservation; solo CancelledError cleans up unregistered STARTING row; registered launch retains reservation."""
    import asyncio
    import types

    from agent_bridge.placement_resume import start_v2_session_guarded

    wt_dir = tmp_path / "wt-v2-guarded"
    wt_dir.mkdir()
    mgr = SessionManager(tmp_db)
    target = SpawnTarget(type="local", cwd=str(wt_dir), project="example", worktree_id="wt-v2-1", explicit_cwd=True)

    class _FakeRegistry:
        def __init__(self) -> None:
            self.records: dict[str, object] = {}

        def list_all(self) -> list[Any]:
            return []

        def get(self, sid: str) -> object | None:
            return self.records.get(sid)

    class _FakeFacade:
        def __init__(self, start_fn: Any) -> None:
            self._legacy = mgr
            self._registry = _FakeRegistry()
            self._actors: dict[str, object] = {}
            self._start_fn = start_fn

        def _legacy_db(self) -> Database:
            return tmp_db

        def _is_starting(self, _sid: str) -> bool:
            return False

        async def start_session(self, *args: Any, **kwargs: Any) -> Any:
            return await self._start_fn(*args, **kwargs)

    # Case A: Two same-key attempts share one reservation before registration.
    # Attempt 1 fails while Attempt 2 is still in-flight -> reservation MUST stay intact!
    sibling_entered = asyncio.Event()
    release_sibling = asyncio.Event()
    calls = {"n": 0}
    shared_sid = "v2-shared-key-1"

    async def _sibling_start(*_args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        sid = kwargs["session_id"]
        if calls["n"] == 1:
            await sibling_entered.wait()
            raise RuntimeError("attempt-1 prep failure")
        sibling_entered.set()
        await release_sibling.wait()
        facade_a._registry.records[sid] = object()
        return types.SimpleNamespace(session_id=sid)

    facade_a = _FakeFacade(_sibling_start)
    t1 = asyncio.create_task(start_v2_session_guarded(
        facade_a, target, creation_key="key-a", effective_caller="caller",
        agent_name="example", caller_session_id=None, mcp_servers=None,
        copilot_args=None, env_overrides=None, caller_owner_ref=None,
        model=None, effort=None, prompt_meta={}, placement_anchor_dir=None,
        allow_additional_anchor=False, existing_session_id=shared_sid,
    ))
    await asyncio.sleep(0)
    t2 = asyncio.create_task(start_v2_session_guarded(
        facade_a, target, creation_key="key-a", effective_caller="caller",
        agent_name="example", caller_session_id=None, mcp_servers=None,
        copilot_args=None, env_overrides=None, caller_owner_ref=None,
        model=None, effort=None, prompt_meta={}, placement_anchor_dir=None,
        allow_additional_anchor=False, existing_session_id=shared_sid,
    ))
    with pytest.raises(RuntimeError, match="attempt-1 prep failure"):
        await t1
    # Reservation MUST still be present in DB while sibling t2 is in-flight!
    assert tmp_db.get_session(shared_sid) is not None
    release_sibling.set()
    res = await t2
    assert res.session_id == shared_sid
    row = tmp_db.get_session(shared_sid)
    assert row is not None and row["status"] == "idle"
    tmp_db.delete_session(shared_sid, release_ownership=True)

    # Case B: Solo attempt cancelled before V2 registration -> STARTING reservation MUST be cleaned up!
    cancel_entered = asyncio.Event()
    solo_sid = "v2-solo-cancel-1"

    async def _cancel_pre_reg(*_args: Any, **_kwargs: Any) -> Any:
        cancel_entered.set()
        await asyncio.sleep(30)

    facade_b = _FakeFacade(_cancel_pre_reg)
    tb = asyncio.create_task(start_v2_session_guarded(
        facade_b, target, creation_key="key-b", effective_caller="caller",
        agent_name="example", caller_session_id=None, mcp_servers=None,
        copilot_args=None, env_overrides=None, caller_owner_ref=None,
        model=None, effort=None, prompt_meta={}, placement_anchor_dir=None,
        allow_additional_anchor=False, existing_session_id=solo_sid,
    ))
    await cancel_entered.wait()
    assert tmp_db.get_session(solo_sid) is not None
    tb.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tb
    assert tmp_db.get_session(solo_sid) is None

    # Case C: Solo attempt cancelled AFTER V2 registration (uncertain launch) -> reservation MUST be retained!
    reg_entered = asyncio.Event()
    reg_sid = "v2-post-reg-cancel-1"

    async def _cancel_post_reg(*_args: Any, **kwargs: Any) -> Any:
        facade_c._registry.records[kwargs["session_id"]] = object()
        reg_entered.set()
        await asyncio.sleep(30)

    facade_c = _FakeFacade(_cancel_post_reg)
    tc = asyncio.create_task(start_v2_session_guarded(
        facade_c, target, creation_key="key-c", effective_caller="caller",
        agent_name="example", caller_session_id=None, mcp_servers=None,
        copilot_args=None, env_overrides=None, caller_owner_ref=None,
        model=None, effort=None, prompt_meta={}, placement_anchor_dir=None,
        allow_additional_anchor=False, existing_session_id=reg_sid,
    ))
    await reg_entered.wait()
    tc.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tc
    assert tmp_db.get_session(reg_sid) is not None
    tmp_db.delete_session(reg_sid, release_ownership=True)


def test_v2_end_persists_shadow_deletion_before_removing_registry_and_reconciles_interrupted_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shadow deletion failure keeps V2 registry entry retryable; interrupted startup reservations are reconciled."""
    import asyncio
    from test_core_v2_routes import _make_v2_client
    from agent_bridge.placement_locality import reconcile_interrupted_v2_reservations

    dir_end = tmp_path / "v2-end-retry"
    dir_end.mkdir()
    client, facade, _transport, _drivers = _make_v2_client(tmp_path, monkeypatch)
    try:
        db = facade._legacy_db()
        assert db is not None
        r1 = client.post(
            "/api/v1/sessions/workspace-creations",
            json={"creation_key": "k-end-retry", "caller_id": "k-end-retry", "target_dir": str(dir_end)},
        )
        assert r1.status_code == 200, r1.text
        sid = r1.json()["session_id"]

        # Inject a transient SQLite delete_session failure on first end_session().
        real_delete = db.delete_session
        fail_once = {"hit": False}

        def _flaky_delete(session_id: str, **kwargs: Any) -> None:
            if session_id == sid and not fail_once["hit"]:
                fail_once["hit"] = True
                raise RuntimeError("injected shadow delete failure")
            real_delete(session_id, **kwargs)

        monkeypatch.setattr(db, "delete_session", _flaky_delete)
        with pytest.raises(RuntimeError, match="injected shadow delete failure"):
            asyncio.run(facade.end_session(sid, force=True))
        # Registry entry MUST remain intact so retrying end_session works!
        assert facade._registry.get(sid) is not None
        assert db.get_session(sid) is not None

        # Retry succeeds and releases both SQLite shadow row and V2 registry entry.
        asyncio.run(facade.end_session(sid, force=True))
        assert facade._registry.get(sid) is None
        assert db.get_session(sid) is None

        # Interrupted pre-registration _core_v2_owned STARTING row is preserved during passive
        # facade construction while an active daemon's guarded start is paused in preparation,
        # and reconciled only once the lifecycle owner activates (reattach_session_hosts).
        from agent_bridge.core_v2.facade import CoreV2SessionFacade

        dir_int = tmp_path / "v2-interrupted"
        dir_int.mkdir()
        shadow = SpawnTarget(
            type="local", cwd=str(dir_int), project="example",
            explicit_cwd=True, venue={"_core_v2_owned": True},
        )
        db.create_session(
            "v2-interrupted-1", "v2-interrupted-1", "example", str(dir_int),
            "local", "starting", time.time(), target_json=shadow.to_json(),
            placement_explicit_dir=norm_path(str(dir_int)),
        )
        # Passive cutover daemon constructs a second CoreV2SessionFacade against the shared DB:
        # must NOT delete the active daemon's paused pre-registration reservation!
        passive_facade = CoreV2SessionFacade(
            legacy_manager=facade._legacy,
            engine=facade._engine,
            registry=facade._registry,
            transport_factory=facade._transport_factory,
            enabled=True,
        )
        assert db.get_session("v2-interrupted-1") is not None
        # Pre-retirement reattach (recover_cold=False) AND passive scan (claim_hosts=False, default recover_cold=True)
        # both preserve incumbent reservations.
        asyncio.run(passive_facade.reattach_session_hosts(recover_cold=False))
        assert db.get_session("v2-interrupted-1") is not None
        asyncio.run(passive_facade.reattach_session_hosts(claim_hosts=False))
        assert db.get_session("v2-interrupted-1") is not None
        # Lifecycle-owner activation (recover_cold=True, claim_hosts=True) reconciles the interrupted reservation.
        asyncio.run(passive_facade.reattach_session_hosts(recover_cold=True, claim_hosts=True))
        assert db.get_session("v2-interrupted-1") is None
        # Direct helper stays safe when no interrupted rows remain.
        assert reconcile_interrupted_v2_reservations(facade) == 0
        r2 = client.post(
            "/api/v1/sessions/workspace-creations",
            json={"creation_key": "k-after-reconcile", "caller_id": "k-after-reconcile", "target_dir": str(dir_int)},
        )
        assert r2.status_code == 200, r2.text

        # Direct Core V2 start_session (e.g. /api/v1/acquisitions on Linux without placement_guarded)
        # enforces placement admission at the common local boundary and refuses an occupied directory!
        dir_acq = tmp_path / "v2-direct-acq"
        dir_acq.mkdir()
        host = local_machine_key()
        assert db.register_live_session(
            session_id="cli-dir-incumbent", machine=host, cwd=str(dir_acq),
            worktree_id=None, repo="example", branch="main", pid=9979, role="worker", now=time.time(),
        ) == "live"
        with pytest.raises(PlacementAdmissionError) as acq_blocked:
            asyncio.run(facade.start_session(
                SpawnTarget(type="local", cwd=str(dir_acq), project="example", explicit_cwd=True),
                agent_name="example",
                use_core_v2=True,
            ))
        assert acq_blocked.value.code == "placement_assigned"
        assert acq_blocked.value.detail()["existing_session_id"] == "cli-dir-incumbent"
    finally:
        client.__exit__(None, None, None)


@pytest.mark.asyncio
async def test_enforce_anchor_policy_async_snapshots_sessions_across_concurrent_mutation(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent _sessions mutation during get_session() must not raise RuntimeError on worker or direct calls."""
    import types

    from agent_bridge.placement_locality import enforce_anchor_policy_async
    from agent_bridge.session_manager import Session
    from agent_bridge.session_start_models import StartSessionRequest
    from agent_bridge.session_status import SessionStatus
    from agent_bridge.worktree_head import HeadInfo

    anchor_dir = tmp_path / "anchor-snapshot-repo"
    anchor_dir.mkdir()
    mgr = SessionManager(tmp_db)
    pred_target = SpawnTarget(
        type="local", cwd=str(anchor_dir), project="example",
        worktree_id="example@anchor", explicit_cwd=True,
    )
    pred_sid = "pred-superseded-1"
    tmp_db.create_session(
        pred_sid, pred_sid, "example", str(anchor_dir),
        "local", "idle", time.time(), target_json=pred_target.to_json(),
    )
    tmp_db.execute_write(
        "UPDATE sessions SET status='stopped', successor_id='succ-ended-1' WHERE id=?",
        (pred_sid,),
    )
    pred_sess = Session(session_id=pred_sid, name=pred_sid, target=pred_target)
    pred_sess.status = SessionStatus.STOPPED
    mgr._sessions[pred_sid] = pred_sess
    unrelated_target = SpawnTarget(type="local", cwd=str(tmp_path / "other"), explicit_cwd=True)

    real_get_session = tmp_db.get_session
    counter = {"n": 0}

    def _mutating_get_session(sid: str) -> dict[str, Any] | None:
        if sid == pred_sid:
            counter["n"] += 1
            extra_id = f"unrelated-{counter['n']}"
            extra_sess = Session(session_id=extra_id, name=extra_id, target=unrelated_target)
            extra_sess.status = SessionStatus.IDLE
            mgr._sessions[extra_id] = extra_sess
        return real_get_session(sid)

    monkeypatch.setattr(tmp_db, "get_session", _mutating_get_session)
    monkeypatch.setattr(
        "agent_bridge.worktree_head.resolve_head",
        lambda _wid: HeadInfo(active=False, occupied=False, tracked=True),
    )

    resolver = types.SimpleNamespace(
        agents={
            "example": types.SimpleNamespace(
                cwd=str(anchor_dir), repo="example", project="example",
                supports_worktrees=True, codespace=None, host=None, ssh=None,
            )
        },
        canonical_agent_name=lambda name: name if name == "example" else None,
    )
    req = StartSessionRequest(
        agent="example",
        target_dir=str(anchor_dir),
        anchor_direct=True,
        anchor_break_glass="direct-anchor",
    )
    new_target = SpawnTarget(
        type="local", cwd=str(anchor_dir), project="example",
        worktree_id="example@anchor", explicit_cwd=True,
    )
    allow_add, out_dir = await enforce_anchor_policy_async(req, new_target, resolver, mgr)
    assert allow_add is False
    assert out_dir == norm_path(str(anchor_dir))
    assert counter["n"] >= 1

    # Direct sync check_placement_before_start also iterates a snapshot safely.
    check_placement_before_start(mgr, new_target, placement_anchor_dir=str(anchor_dir))
    assert counter["n"] >= 2


def test_purged_expired_cli_preserves_durable_assignment_until_concluded_or_explicit_end(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Purging an expired CLI row after 3600s preserves assignment evidence until Worktrees concludes or explicit end."""
    from fastapi import HTTPException

    from agent_bridge.placement_admission import known_worktree_session_ids
    from agent_bridge.routes.sessions import _enforce_worktree_head_guard
    from agent_bridge.worktree_head import HeadInfo

    wt_dir = tmp_path / "wt-purged-cli"
    wt_dir.mkdir()
    host = local_machine_key()
    t0 = 1_700_000_000.0

    assert tmp_db.register_live_session(
        session_id="cli-purged-1", machine=host, cwd=str(wt_dir),
        worktree_id="wt-purge-1", repo="example", branch="main", pid=9981, role="worker", now=t0,
    ) == "live"
    # Phase 1: expire after lease lapse; Phase 2: purge after 3600s grace window.
    assert tmp_db.reap_stale_live_sessions(now=t0 + 600.0, pid_alive=lambda _p: False) == 1
    tmp_db.reap_stale_live_sessions(now=t0 + 5000.0, pid_alive=lambda _p: False)
    assert tmp_db.get_live_session("cli-purged-1") is None

    mgr = SessionManager(tmp_db)
    assert "cli-purged-1" in known_worktree_session_ids(mgr, "wt-purge-1")

    monkeypatch.setattr(
        "agent_bridge.worktree_head.resolve_head",
        lambda _wid: HeadInfo(
            active=True, occupied=True, head_session="cli-purged-1", state="active", tracked=True,
        ),
    )
    with pytest.raises(HTTPException) as head_blocked:
        _enforce_worktree_head_guard("wt-purge-1", mgr)
    assert head_blocked.value.status_code == 409

    with pytest.raises(PlacementAdmissionError) as wt_blocked:
        check_placement_before_start(
            mgr,
            SpawnTarget(
                type="local", cwd=str(wt_dir), project="example",
                worktree_id="wt-purge-1", explicit_cwd=True,
            ),
        )
    assert wt_blocked.value.code == "placement_assigned"
    assert wt_blocked.value.detail()["existing_session_id"] == "cli-purged-1"

    with pytest.raises(PlacementAdmissionError) as dir_blocked:
        check_placement_before_start(
            mgr,
            SpawnTarget(
                type="local", cwd=str(wt_dir), project=None,
                worktree_id=None, explicit_cwd=True,
            ),
        )
    assert dir_blocked.value.code == "placement_assigned"
    assert dir_blocked.value.detail()["existing_session_id"] == "cli-purged-1"
    assert dir_blocked.value.detail()["worktree_id"] == "wt-purge-1"

    # Once Worktrees confirms the head concluded, creation is permitted and durable evidence is pruned.
    monkeypatch.setattr(
        "agent_bridge.worktree_head.resolve_head",
        lambda _wid: HeadInfo(
            active=False, occupied=False, head_session=None, state=None, tracked=True,
        ),
    )
    check_placement_before_start(
        mgr,
        SpawnTarget(type="local", cwd=str(wt_dir), project=None, worktree_id=None, explicit_cwd=True),
    )
    assert "cli-purged-1" not in known_worktree_session_ids(mgr, "wt-purge-1")

    # Normal graceful CLI shutdown (deregister_live_session) preserves durable assignment evidence
    # while the Worktrees head remains unconcluded; conclusion or authorized take-over retires it.
    wt_dir2 = tmp_path / "wt-purged-cli-2"
    wt_dir2.mkdir()
    assert tmp_db.register_live_session(
        session_id="cli-dereg-1", machine=host, cwd=str(wt_dir2),
        worktree_id="wt-purge-2", repo="example", branch="main", pid=9982, role="worker", now=t0,
    ) == "live"
    assert tmp_db.deregister_live_session("cli-dereg-1") is True
    assert tmp_db.get_live_session("cli-dereg-1") is None
    assert "cli-dereg-1" in known_worktree_session_ids(mgr, "wt-purge-2")

    monkeypatch.setattr(
        "agent_bridge.worktree_head.resolve_head",
        lambda _wid: HeadInfo(
            active=True, occupied=True, head_session="cli-dereg-1", state="active", tracked=True,
        ),
    )
    with pytest.raises(HTTPException) as dereg_head_blocked:
        _enforce_worktree_head_guard("wt-purge-2", mgr)
    assert dereg_head_blocked.value.status_code == 409

    with pytest.raises(PlacementAdmissionError) as dereg_wt_blocked:
        check_placement_before_start(
            mgr,
            SpawnTarget(
                type="local", cwd=str(wt_dir2), project="example",
                worktree_id="wt-purge-2", explicit_cwd=True,
            ),
        )
    assert dereg_wt_blocked.value.code == "placement_assigned"
    assert dereg_wt_blocked.value.detail()["existing_session_id"] == "cli-dereg-1"

    with pytest.raises(PlacementAdmissionError) as dereg_dir_blocked:
        check_placement_before_start(
            mgr,
            SpawnTarget(
                type="local", cwd=str(wt_dir2), project=None,
                worktree_id=None, explicit_cwd=True,
            ),
        )
    assert dereg_dir_blocked.value.code == "placement_assigned"
    assert dereg_dir_blocked.value.detail()["existing_session_id"] == "cli-dereg-1"

    # Confirmed conclusion retires the deregistered CLI's durable assignment evidence.
    monkeypatch.setattr(
        "agent_bridge.worktree_head.resolve_head",
        lambda _wid: HeadInfo(
            active=False, occupied=False, head_session=None, state=None, tracked=True,
        ),
    )
    check_placement_before_start(
        mgr,
        SpawnTarget(type="local", cwd=str(wt_dir2), project=None, worktree_id=None, explicit_cwd=True),
    )
    assert "cli-dereg-1" not in known_worktree_session_ids(mgr, "wt-purge-2")

    # Explicit authorized take-over retires durable assignment evidence immediately.
    assert tmp_db.register_live_session(
        session_id="cli-takeover-1", machine=host, cwd=str(wt_dir2),
        worktree_id="wt-purge-2", repo="example", branch="main", pid=9983, role="worker", now=t0,
    ) == "live"
    assert tmp_db.expire_live_sessions_for_worktree("wt-purge-2", now=t0 + 10.0, expected_session_id="cli-takeover-1") == 1
    assert "cli-takeover-1" not in known_worktree_session_ids(mgr, "wt-purge-2")
    # Late graceful-exit deregister from the taken-over CLI process must NOT resurrect assignment evidence.
    assert tmp_db.deregister_live_session("cli-takeover-1") is True
    assert "cli-takeover-1" not in known_worktree_session_ids(mgr, "wt-purge-2")


@pytest.mark.asyncio
async def test_concurrent_direct_v2_start_session_same_key_refcounts_shared_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Overlapping direct facade.start_session calls sharing sid keep the SQLite reservation when attempt 1 fails."""
    import asyncio
    from test_core_v2_routes import _make_v2_client

    target_dir = tmp_path / "v2-direct-overlap"
    target_dir.mkdir()
    client, facade, _transport, _drivers = _make_v2_client(tmp_path, monkeypatch)
    try:
        db = facade._legacy_db()
        assert db is not None
        second_entered = asyncio.Event()
        release_second = asyncio.Event()
        calls = {"n": 0}
        real_policy = facade._check_hosting_policy

        async def _gated_policy(target: Any, *, operation: str = "launch") -> None:
            await real_policy(target, operation=operation)
            calls["n"] += 1
            if calls["n"] == 1:
                await second_entered.wait()
                raise RuntimeError("direct-attempt-1 failure")
            if calls["n"] == 2:
                second_entered.set()
                await release_second.wait()

        monkeypatch.setattr(facade, "_check_hosting_policy", _gated_policy)
        shared_target = SpawnTarget(
            type="local", cwd=str(target_dir), project="example", explicit_cwd=True,
        )
        t1 = asyncio.create_task(
            facade.start_session(
                shared_target, agent_name="example", creation_key="k-direct-overlap", use_core_v2=True,
            )
        )
        await asyncio.sleep(0)
        t2 = asyncio.create_task(
            facade.start_session(
                shared_target, agent_name="example", creation_key="k-direct-overlap", use_core_v2=True,
            )
        )
        with pytest.raises(RuntimeError, match="direct-attempt-1 failure"):
            await t1

        # Reservation MUST remain intact while t2 is still paused before registration!
        inflight = facade.__dict__.get("_v2_guarded_start_inflight", {})
        assert len(inflight) == 1
        shared_sid, refcount = next(iter(inflight.items()))
        assert refcount == 1
        assert db.get_session(shared_sid) is not None

        # A distinct-key caller targeting the same directory is still refused while t2 holds the reservation.
        with pytest.raises(PlacementAdmissionError) as comp_blocked:
            await facade.start_session(
                shared_target, agent_name="example", creation_key="k-direct-competitor", use_core_v2=True,
            )
        assert comp_blocked.value.code == "placement_assigned"

        release_second.set()
        view = await t2
        assert view.session_id == shared_sid
        row = db.get_session(shared_sid)
        assert row is not None and row["status"] == "idle"
        assert shared_sid not in facade.__dict__.get("_v2_guarded_start_inflight", {})
    finally:
        client.__exit__(None, None, None)


def test_incumbent_cli_coresident_with_additional_anchor_survives_shutdown_and_purge_while_newcomer_blocked(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Incumbent CLI co-resident with an additional-anchor bridge can re-register after graceful shutdown or purge; newcomers stay blocked."""
    anchor_dir = tmp_path / "anchor-coresident-shutdown"
    anchor_dir.mkdir()
    host = local_machine_key()
    t0 = 1_700_000_000.0

    # 1. CLI A registers first on anchor_dir.
    assert tmp_db.register_live_session(
        session_id="cli-inc-a", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9950, role="worker", now=t0,
    ) == "live"

    # 2. Additional-anchor managed bridge B joins at t0 + 10.
    anchor_target = SpawnTarget(
        type="local", cwd=str(anchor_dir), project="example",
        worktree_id="example@anchor", explicit_cwd=True,
    )
    tmp_db.create_session(
        "bridge-add-b", "bridge-add-b", "example", str(anchor_dir), "local", "idle", t0 + 10.0,
        target_json=anchor_target.to_json(),
        placement_worktree_id="example@anchor",
        placement_anchor_dir=str(anchor_dir),
        allow_additional_anchor=True,
        local_machine=host,
    )

    # 3. CLI A performs normal graceful shutdown (deletes live_sessions row, keeps cli_placement_assignments).
    assert tmp_db.deregister_live_session("cli-inc-a") is True
    assert tmp_db.get_live_session("cli-inc-a") is None

    # 4. Same conversation resumes (new PID) and later heartbeats -> BOTH succeed!
    assert tmp_db.register_live_session(
        session_id="cli-inc-a", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9951, role="worker", now=t0 + 60.0,
    ) == "live"
    assert tmp_db.register_live_session(
        session_id="cli-inc-a", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9951, role="worker", now=t0 + 90.0,
    ) == "live"

    # 5. CLI A expires and is purged past 3600s -> resuming same conversation STILL succeeds!
    assert tmp_db.reap_stale_live_sessions(now=t0 + 600.0, pid_alive=lambda _p: False) == 1
    tmp_db.reap_stale_live_sessions(now=t0 + 5000.0, pid_alive=lambda _p: False)
    assert tmp_db.get_live_session("cli-inc-a") is None
    assert tmp_db.register_live_session(
        session_id="cli-inc-a", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9952, role="worker", now=t0 + 5100.0,
    ) == "live"

    # 6. Unrelated newcomer at the same anchor is still refused as reserved!
    assert tmp_db.register_live_session(
        session_id="cli-unrelated-newcomer", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9953, role="worker", now=t0 + 5110.0,
    ) == "reserved"


@pytest.mark.asyncio
async def test_direct_v2_start_session_on_stopped_row_reserves_ownership_before_awaits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Directly restarting a stopped V2 session restores ownership and starting status before awaits, rolling back on failure."""
    import asyncio
    from test_core_v2_routes import _make_v2_client

    target_dir = tmp_path / "v2-stopped-reentry"
    target_dir.mkdir()
    host = local_machine_key()
    client, facade, _transport, _drivers = _make_v2_client(tmp_path, monkeypatch)
    try:
        db = facade._legacy_db()
        assert db is not None
        target = SpawnTarget(type="local", cwd=str(target_dir), project="example", explicit_cwd=True)
        v1 = await facade.start_session(target, agent_name="example", use_core_v2=True)
        sid = v1.session_id
        await facade.stop_session(sid)
        row_stopped = db.get_session(sid)
        assert row_stopped is not None and row_stopped["status"] == "stopped"

        entered = asyncio.Event()
        release = asyncio.Event()
        fail_next = {"flag": False}
        real_policy = facade._check_hosting_policy

        async def _gated_policy(tgt: Any, *, operation: str = "launch") -> None:
            await real_policy(tgt, operation=operation)
            entered.set()
            await release.wait()
            if fail_next["flag"]:
                raise RuntimeError("reentry hosting failure")

        monkeypatch.setattr(facade, "_check_hosting_policy", _gated_policy)

        # Case 1: While paused before actor.ensure(), SQLite row is 'starting' and competing CLI is refused!
        reentry_task = asyncio.create_task(
            facade.start_session(target, agent_name="example", session_id=sid, use_core_v2=True)
        )
        await asyncio.wait_for(entered.wait(), timeout=10.0)
        row_mid = db.get_session(sid)
        assert row_mid is not None and row_mid["status"] == "starting"
        assert db.register_live_session(
            session_id="cli-racer-mid", machine=host, cwd=str(target_dir),
            worktree_id=None, repo="example", branch="main", pid=9961, role="worker", now=time.time(),
        ) == "reserved"
        release.set()
        v2 = await reentry_task
        assert v2.session_id == sid
        row_idle = db.get_session(sid)
        assert row_idle is not None and row_idle["status"] == "idle"

        # Case 2: Failed re-entry restores prior 'stopped' status (without deleting the row) and releases ownership.
        await facade.stop_session(sid)
        entered.clear()
        release.clear()
        fail_next["flag"] = True
        fail_task = asyncio.create_task(
            facade.start_session(target, agent_name="example", session_id=sid, use_core_v2=True)
        )
        await asyncio.wait_for(entered.wait(), timeout=10.0)
        release.set()
        with pytest.raises(RuntimeError, match="reentry hosting failure"):
            await fail_task
        row_after_fail = db.get_session(sid)
        assert row_after_fail is not None and row_after_fail["status"] == "stopped"
        assert db.register_live_session(
            session_id="cli-after-fail", machine=host, cwd=str(target_dir),
            worktree_id=None, repo="example", branch="main", pid=9962, role="worker", now=time.time(),
        ) == "live"
    finally:
        client.__exit__(None, None, None)


def test_stopped_resume_reconciles_current_execution_dir_after_nested_git_init(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Resume checks current execution dir (not only stored placement_dir) after nested git init, blocking live CLI and rebinding on admit."""
    import json

    from agent_bridge.placement_resume import restore_placement_ownership_for_resume
    from agent_bridge.session_manager import Session
    from agent_bridge.session_status import SessionStatus

    outer = tmp_path / "outer-repo"
    sub = outer / "sub"
    sub.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(outer)], check=True)
    host = local_machine_key()
    t0 = time.time()

    # 1. Start in outer/sub when only outer/.git exists -> placement_dir binds to outer.
    target = SpawnTarget(type="local", cwd=str(sub), project="example", explicit_cwd=True)
    tmp_db.create_session(
        "sess-nested-resume", "sess-nested-resume", "example", str(sub),
        "local", "idle", t0, target_json=target.to_json(),
        placement_explicit_dir=norm_path(str(outer)),
        local_machine=host,
    )
    tmp_db.update_session_status("sess-nested-resume", "stopped", t0 + 1.0)
    tmp_db.release_worktree_ownership(session_id="sess-nested-resume")

    # 2. Initialize nested repo outer/sub/.git and register a fresh CLI in outer/sub.
    subprocess.run(["git", "init", "-q", str(sub)], check=True)
    assert tmp_db.register_live_session(
        session_id="cli-nested-sub", machine=host, cwd=str(sub),
        worktree_id=None, repo="sub", branch="main", pid=9971, role="worker", now=t0 + 2.0,
    ) == "live"

    mgr = SessionManager(tmp_db)
    sess = Session(session_id="sess-nested-resume", name="sess-nested-resume", target=target)
    sess.status = SessionStatus.STOPPED

    # 3. Resuming MUST detect the CLI in outer/sub and refuse!
    with pytest.raises(PlacementAdmissionError) as blocked:
        restore_placement_ownership_for_resume(mgr, sess, now=t0 + 3.0)
    assert blocked.value.code == "placement_assigned"
    assert blocked.value.detail()["existing_session_id"] == "cli-nested-sub"

    # 4. Once the CLI exits, resume succeeds and reconciles stored placement_dir + ownership to outer/sub.
    assert tmp_db.deregister_live_session("cli-nested-sub") is True
    restore_placement_ownership_for_resume(mgr, sess, now=t0 + 4.0)
    updated_row = tmp_db.get_session("sess-nested-resume")
    assert updated_row is not None and updated_row["status"] == "starting"
    cfg = json.loads(updated_row["config_json"])
    assert cfg["placement_dir"] == norm_path(str(sub))
    # Subsequent CLI in outer/sub is now blocked by the reconciled ownership!
    assert tmp_db.register_live_session(
        session_id="cli-nested-sub-2", machine=host, cwd=str(sub),
        worktree_id=None, repo="sub", branch="main", pid=9972, role="worker", now=t0 + 5.0,
    ) == "reserved"


def test_create_session_revalidates_durable_cli_assignment_after_register_and_deregister(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """create_session revalidates cli_placement_assignments outside the lock and retries if the snapshot changes."""
    from agent_bridge.worktree_head import HeadInfo

    wt_dir = tmp_path / "wt-mid-prep"
    wt_dir.mkdir()
    host = local_machine_key()
    t0 = time.time()

    # CLI registers and immediately deregisters during plugin preparation -> only cli_placement_assignments remains.
    assert tmp_db.register_live_session(
        session_id="cli-mid-1", machine=host, cwd=str(wt_dir),
        worktree_id="wt-mid-1", repo="example", branch="main", pid=9931, role="worker", now=t0,
    ) == "live"
    assert tmp_db.deregister_live_session("cli-mid-1") is True
    assert tmp_db.get_live_session("cli-mid-1") is None

    target = SpawnTarget(
        type="local", cwd=str(wt_dir), project="example", worktree_id="wt-mid-1", explicit_cwd=True,
    )
    # 1. Unconcluded head blocks transactional create_session without inserting any session row.
    monkeypatch.setattr(
        "agent_bridge.worktree_head.resolve_head",
        lambda _wid: HeadInfo(active=True, occupied=True, head_session="cli-mid-1", state="active", tracked=True),
    )
    with pytest.raises(PlacementAdmissionError) as blocked1:
        tmp_db.create_session(
            "sess-mid-1", "sess-mid-1", "example", str(wt_dir), "local", "starting", t0 + 1.0,
            target_json=target.to_json(), placement_worktree_id="wt-mid-1",
            placement_explicit_dir=str(wt_dir), local_machine=host,
        )
    assert blocked1.value.code == "placement_assigned"
    assert blocked1.value.detail()["existing_session_id"] == "cli-mid-1"
    assert tmp_db.get_session("sess-mid-1") is None

    # 2. If cli-mid-1 concludes while a second CLI registers+deregisters mid-lookup, retry detects cli-mid-2!
    call_n = {"n": 0}

    def _racy_head(_wid: str) -> HeadInfo:
        call_n["n"] += 1
        if call_n["n"] == 1:
            assert tmp_db.register_live_session(
                session_id="cli-mid-2", machine=host, cwd=str(wt_dir),
                worktree_id="wt-mid-1", repo="example", branch="main", pid=9932, role="worker", now=t0 + 2.0,
            ) == "live"
            assert tmp_db.deregister_live_session("cli-mid-2") is True
            return HeadInfo(active=False, occupied=False, head_session=None, state=None, tracked=True)
        return HeadInfo(active=True, occupied=True, head_session="cli-mid-2", state="active", tracked=True)

    monkeypatch.setattr("agent_bridge.worktree_head.resolve_head", _racy_head)
    with pytest.raises(PlacementAdmissionError) as blocked2:
        tmp_db.create_session(
            "sess-mid-2", "sess-mid-2", "example", str(wt_dir), "local", "starting", t0 + 3.0,
            target_json=target.to_json(), placement_worktree_id="wt-mid-1",
            placement_explicit_dir=str(wt_dir), local_machine=host,
        )
    assert blocked2.value.code == "placement_assigned"
    assert blocked2.value.detail()["existing_session_id"] == "cli-mid-2"
    assert tmp_db.get_session("sess-mid-2") is None

    # 3. Once cli-mid-2 also concludes, create_session commits cleanly.
    monkeypatch.setattr(
        "agent_bridge.worktree_head.resolve_head",
        lambda _wid: HeadInfo(active=False, occupied=False, head_session=None, state=None, tracked=True),
    )
    tmp_db.create_session(
        "sess-mid-3", "sess-mid-3", "example", str(wt_dir), "local", "starting", t0 + 4.0,
        target_json=target.to_json(), placement_worktree_id="wt-mid-1",
        placement_explicit_dir=str(wt_dir), local_machine=host,
    )
    assert tmp_db.get_session("sess-mid-3") is not None


def test_ambient_cli_native_id_change_beside_additional_anchor_refused_while_cli_mode_rollover_heartbeats(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Ambient (cli_mode=0) ID change cannot borrow rollover exemption beside additional-anchor; cli_mode=1 rollover folds and heartbeats."""
    anchor_dir = tmp_path / "anchor-rollover-mode"
    anchor_dir.mkdir()
    host = local_machine_key()
    t0 = 1_700_000_000.0

    # Ambient incumbent (cli_mode=0) + additional-anchor bridge.
    assert tmp_db.register_live_session(
        session_id="cli-amb-1", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9940,
        role="worker", process_started_at=t0 - 5.0, now=t0,
    ) == "live"
    anchor_target = SpawnTarget(
        type="local", cwd=str(anchor_dir), project="example",
        worktree_id="example@anchor", explicit_cwd=True,
    )
    tmp_db.create_session(
        "bridge-add-roll", "bridge-add-roll", "example", str(anchor_dir), "local", "idle", t0 + 10.0,
        target_json=anchor_target.to_json(), placement_worktree_id="example@anchor",
        placement_anchor_dir=str(anchor_dir), allow_additional_anchor=True, local_machine=host,
    )
    # Different native ID from ambient (cli_mode=0) process is refused immediately (never accepted then rejected on heartbeat).
    assert tmp_db.register_live_session(
        session_id="cli-amb-2", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9940,
        role="worker", process_started_at=t0 - 5.0, now=t0 + 20.0,
    ) == "reserved"

    # Foldable cli_mode=1 incumbent rolls over to a new ID and its subsequent heartbeat also succeeds.
    tmp_db.execute_write("UPDATE live_sessions SET cli_mode=1 WHERE session_id='cli-amb-1'")
    assert tmp_db.register_live_session(
        session_id="cli-mode-2", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9940,
        role="worker", process_started_at=t0 - 5.0, now=t0 + 30.0,
    ) == "live"
    assert tmp_db.register_live_session(
        session_id="cli-mode-2", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9940,
        role="worker", process_started_at=t0 - 5.0, now=t0 + 60.0,
    ) == "live"


def test_whitespace_ending_directory_keys_match_equivalent_spellings(tmp_path: Path, tmp_db: Database) -> None:
    """Trailing whitespace is preserved in lexical_path_key and norm_path so equivalent spellings share one key."""
    import os

    from agent_bridge.placement_admission import lexical_path_key

    assert lexical_path_key("   ") is None
    assert norm_path("   ") is None
    assert lexical_path_key("/tmp/checkout ") == lexical_path_key("/tmp/checkout /")
    assert lexical_path_key("/tmp/checkout ") != lexical_path_key("/tmp/checkout")
    assert norm_path("/tmp/checkout ") == norm_path("/tmp/checkout /")
    assert norm_path("/tmp/checkout ") != norm_path("/tmp/checkout")
    if os.name != "nt":
        ws_dir = tmp_path / "checkout "
        ws_dir.mkdir()
        host = local_machine_key()
        assert tmp_db.register_live_session(
            session_id="cli-ws-1", machine=host, cwd=str(ws_dir),
            worktree_id=None, repo="example", branch="main", pid=9945, role="worker", now=time.time(),
        ) == "live"
        mgr = SessionManager(tmp_db)
        with pytest.raises(PlacementAdmissionError) as ws_blocked:
            check_placement_before_start(
                mgr,
                SpawnTarget(type="local", cwd=f"{ws_dir}/", project=None, worktree_id=None, explicit_cwd=True),
            )
        assert ws_blocked.value.code == "placement_assigned"


@pytest.mark.asyncio
async def test_late_discovered_stale_cli_in_pre_plugin_check_runs_head_lookup_off_event_loop(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Late-discovered stale CLI during launch preparation resolves Worktrees head off the event loop before plugin prep."""
    import threading

    from agent_bridge.placement_resume import prepare_local_launch_guarded
    from agent_bridge.worktree_head import HeadInfo

    wt_dir = tmp_path / "wt-late-cli"
    wt_dir.mkdir()
    host = local_machine_key()
    t0 = time.time()
    assert tmp_db.register_live_session(
        session_id="cli-late-1", machine=host, cwd=str(wt_dir),
        worktree_id="wt-late-1", repo="example", branch="main", pid=9946, role="worker", now=t0,
    ) == "live"
    assert tmp_db.deregister_live_session("cli-late-1") is True

    loop_tid = threading.get_ident()
    head_tids: list[int] = []
    plugin_prep_called = {"hit": False}

    def _off_loop_head(_wid: str) -> HeadInfo:
        head_tids.append(threading.get_ident())
        return HeadInfo(active=True, occupied=True, head_session="cli-late-1", state="active", tracked=True)

    async def _fake_resolve_worktree(_target: Any, _env: dict[str, str]) -> dict[str, Any]:
        return {
            "launch": {
                "work_dir": str(wt_dir),
                "cmd": ["copilot"],
                "env": {},
                "worktree_id": "wt-late-1",
            }
        }

    def _forbid_plugin_prep(*_args: Any, **_kwargs: Any) -> Any:
        plugin_prep_called["hit"] = True
        raise AssertionError("plugin preparation must not run after placement refusal")

    monkeypatch.setattr("agent_bridge.worktree_head.resolve_head", _off_loop_head)
    monkeypatch.setattr("agent_bridge.transport._resolve_worktree", _fake_resolve_worktree)
    monkeypatch.setattr("agent_bridge.venue_plugins.prepare_local_plugins", _forbid_plugin_prep)
    monkeypatch.setattr("agent_bridge.hosting_policy.require_path_hosting", lambda _p: None)
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())

    mgr = SessionManager(tmp_db)
    target = SpawnTarget(
        type="local", cwd="", project="example", worktree_id=None,
        explicit_cwd=False, local_plugin_preparation=True,
    )
    with pytest.raises(PlacementAdmissionError) as blocked:
        await prepare_local_launch_guarded(
            mgr, target, "sess-late-1",
            exclude_session_ids=(), placement_anchor_dir=None,
            allow_additional_anchor=False, agent_name="example", head_cache={},
        )
    assert blocked.value.code == "placement_assigned"
    assert blocked.value.detail()["existing_session_id"] == "cli-late-1"
    assert head_tids and all(tid != loop_tid for tid in head_tids)
    assert plugin_prep_called["hit"] is False


@pytest.mark.asyncio
async def test_full_start_offloads_retained_and_late_arriving_durable_cli_head_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full V2 start runs both retained and late-arriving durable CLI head checks off the event loop without stalling heartbeats."""
    import asyncio
    import threading
    from test_core_v2_routes import _make_v2_client

    from agent_bridge.worktree_head import HeadInfo

    wt_dir = tmp_path / "wt-offloop-full-start"
    wt_dir.mkdir()
    host = local_machine_key()
    client, facade, _transport, _drivers = _make_v2_client(tmp_path, monkeypatch)
    try:
        db = facade._legacy_db()
        assert db is not None
        loop_tid = threading.get_ident()
        head_tids: list[int] = []
        head_entered = threading.Event()
        release_head = threading.Event()
        t0 = time.time()

        # 1. Retained assignment: CLI deregisters, preflight gets tracked=False (row retained in cli_placement_assignments),
        #    create_session_async MUST still run its transactional recheck resolve_head off the event loop!
        assert db.register_live_session(
            session_id="cli-retained-1", machine=host, cwd=str(wt_dir),
            worktree_id="wt-offloop-1", repo="example", branch="main", pid=9947, role="worker", now=t0,
        ) == "live"
        assert db.deregister_live_session("cli-retained-1") is True

        def _slow_retained_head(_wid: str) -> HeadInfo:
            head_tids.append(threading.get_ident())
            head_entered.set()
            assert release_head.wait(timeout=5.0)
            return HeadInfo(active=False, occupied=False, head_session=None, state=None, tracked=False)

        monkeypatch.setattr("agent_bridge.worktree_head.resolve_head", _slow_retained_head)
        target = SpawnTarget(
            type="local", cwd=str(wt_dir), project="example", worktree_id="wt-offloop-1", explicit_cwd=True,
        )
        start_task = asyncio.create_task(
            facade.start_session(target, agent_name="example", use_core_v2=True)
        )
        # Verify the event loop remains responsive while resolve_head blocks on a worker thread.
        loop_ticks = 0
        while not head_entered.is_set() and loop_ticks < 200:
            await asyncio.sleep(0.01)
            loop_ticks += 1
        assert head_entered.is_set()
        # Tick again while the worker thread is actively blocked inside resolve_head!
        await asyncio.sleep(0.02)
        release_head.set()
        view = await start_task
        assert view.session_id.startswith("v2-")
        assert len(head_tids) >= 2  # preflight + create_session_async transactional recheck
        assert all(tid != loop_tid for tid in head_tids)
        await facade.end_session(view.session_id, force=True)

        # 2. Late-arriving assignment: clean preflight, then CLI registers+deregisters right before create_session_async.
        wt_dir2 = tmp_path / "wt-offloop-late-start"
        wt_dir2.mkdir()
        head_tids.clear()
        head_entered.clear()
        release_head.clear()
        real_create = db.create_session
        injected = {"done": False}

        def _inject_late_cli(*args: Any, **kwargs: Any) -> Any:
            if not injected["done"]:
                injected["done"] = True
                assert db.register_live_session(
                    session_id="cli-late-arrive", machine=host, cwd=str(wt_dir2),
                    worktree_id="wt-offloop-2", repo="example", branch="main", pid=9948, role="worker", now=time.time(),
                ) == "live"
                assert db.deregister_live_session("cli-late-arrive") is True
            return real_create(*args, **kwargs)

        def _slow_late_head(_wid: str) -> HeadInfo:
            head_tids.append(threading.get_ident())
            head_entered.set()
            assert release_head.wait(timeout=5.0)
            return HeadInfo(active=True, occupied=True, head_session="cli-late-arrive", state="active", tracked=True)

        monkeypatch.setattr(db, "create_session", _inject_late_cli)
        monkeypatch.setattr("agent_bridge.worktree_head.resolve_head", _slow_late_head)
        target2 = SpawnTarget(
            type="local", cwd=str(wt_dir2), project="example", worktree_id="wt-offloop-2", explicit_cwd=True,
        )
        late_task = asyncio.create_task(
            facade.start_session(target2, agent_name="example", use_core_v2=True)
        )
        ticks2 = 0
        while not head_entered.is_set() and ticks2 < 200:
            await asyncio.sleep(0.01)
            ticks2 += 1
        assert head_entered.is_set()
        await asyncio.sleep(0.02)
        release_head.set()
        with pytest.raises(PlacementAdmissionError) as late_blocked:
            await late_task
        assert late_blocked.value.code == "placement_assigned"
        assert late_blocked.value.detail()["existing_session_id"] == "cli-late-arrive"
        assert head_tids and all(tid != loop_tid for tid in head_tids)
    finally:
        client.__exit__(None, None, None)


def test_additional_anchor_blocked_when_cli_owner_retains_live_messages_custody(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Additional-anchor creation refuses when a live or deregistered local CLI owner holds live_messages custody."""
    from agent_bridge.runtime_custody import RuntimeInstallation, RuntimeProducer

    anchor_dir = tmp_path / "anchor-cli-custody"
    anchor_dir.mkdir()
    host = local_machine_key()
    t0 = time.time()

    assert tmp_db.register_live_session(
        session_id="cli-anchor-custody-1", machine=host, cwd=str(anchor_dir),
        worktree_id="example@anchor", repo="example", branch="main", pid=9935, role="worker", now=t0,
    ) == "live"
    owner = RuntimeInstallation(
        "installation-cli-cust", "source-cli-cust", str(tmp_db.db_path.parent), str(tmp_db.db_path.absolute()),
    )
    epoch = tmp_db.initialize_runtime_epoch(owner)
    admission = tmp_db.enroll_runtime_producer(
        owner, epoch.epoch, RuntimeProducer("frontend-cli-cust", 505, "native-birth-cli"),
    )
    tmp_db.execute_write(
        "INSERT INTO live_messages (session_id, sender, body, kind, delivery, created_at, runtime_custody_json) "
        "VALUES (?, 'peer', 'work', 'prompt', 'queue', ?, ?)",
        ("cli-anchor-custody-1", t0, admission.document()),
    )
    anchor_target = SpawnTarget(
        type="local", cwd=str(anchor_dir), project="example",
        worktree_id="example@anchor", explicit_cwd=True,
    )
    # Blocked while CLI is live.
    with pytest.raises(PlacementAdmissionError) as held_live:
        tmp_db.create_session(
            "bridge-add-cust-1", "bridge-add-cust-1", "example", str(anchor_dir), "local", "starting", t0 + 1.0,
            target_json=anchor_target.to_json(), placement_worktree_id="example@anchor",
            placement_anchor_dir=str(anchor_dir), allow_additional_anchor=True, local_machine=host,
        )
    assert held_live.value.code == "anchor_custody_held"
    assert held_live.value.detail()["existing_session_id"] == "cli-anchor-custody-1"

    # Still blocked after CLI deregisters (only cli_placement_assignments + live_messages remain, no managed row).
    assert tmp_db.deregister_live_session("cli-anchor-custody-1") is True
    assert tmp_db.get_live_session("cli-anchor-custody-1") is None
    with pytest.raises(PlacementAdmissionError) as held_durable:
        tmp_db.create_session(
            "bridge-add-cust-2", "bridge-add-cust-2", "example", str(anchor_dir), "local", "starting", t0 + 2.0,
            target_json=anchor_target.to_json(), placement_worktree_id="example@anchor",
            placement_anchor_dir=str(anchor_dir), allow_additional_anchor=True, local_machine=host,
        )
    assert held_durable.value.code == "anchor_custody_held"
    assert held_durable.value.detail()["existing_session_id"] == "cli-anchor-custody-1"


@pytest.mark.asyncio
async def test_same_id_cli_resume_during_resolve_head_not_erased_by_stale_head_result(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A same-ID CLI resume+deregister mid-resolve_head increments revision so stale head results neither prune nor admit."""
    from agent_bridge.placement_locality import create_session_async
    from agent_bridge.worktree_head import HeadInfo

    wt_dir = tmp_path / "wt-aba-revision"
    wt_dir.mkdir()
    host = local_machine_key()
    t0 = time.time()

    assert tmp_db.register_live_session(
        session_id="cli-same-id", machine=host, cwd=str(wt_dir),
        worktree_id="wt-aba-1", repo="example", branch="main", pid=9936, role="worker", now=t0,
    ) == "live"
    assert tmp_db.deregister_live_session("cli-same-id") is True

    calls = {"n": 0}

    def _racy_same_id_head(_wid: str) -> HeadInfo:
        calls["n"] += 1
        if calls["n"] == 1:
            # Same native session ID resumes and deregisters while stale head lookup is in flight!
            assert tmp_db.register_live_session(
                session_id="cli-same-id", machine=host, cwd=str(wt_dir),
                worktree_id="wt-aba-1", repo="example", branch="main", pid=9937, role="worker", now=t0 + 5.0,
            ) == "live"
            assert tmp_db.deregister_live_session("cli-same-id") is True
            return HeadInfo(active=False, occupied=False, head_session=None, state=None, tracked=True)
        return HeadInfo(active=True, occupied=True, head_session="cli-same-id", state="active", tracked=True)

    monkeypatch.setattr("agent_bridge.worktree_head.resolve_head", _racy_same_id_head)
    target = SpawnTarget(
        type="local", cwd=str(wt_dir), project="example", worktree_id="wt-aba-1", explicit_cwd=True,
    )
    with pytest.raises(PlacementAdmissionError) as blocked:
        await create_session_async(
            tmp_db, "sess-aba-1", "sess-aba-1", "example", str(wt_dir), "local", "starting", t0 + 10.0,
            target_json=target.to_json(), placement_worktree_id="wt-aba-1",
            placement_explicit_dir=str(wt_dir), local_machine=host,
        )
    assert blocked.value.code == "placement_assigned"
    assert blocked.value.detail()["existing_session_id"] == "cli-same-id"
    assert calls["n"] == 2
    assert tmp_db.get_session("sess-aba-1") is None
    # Refreshed durable assignment row MUST still be present in cli_placement_assignments!
    rows = tmp_db.execute_read("SELECT revision FROM cli_placement_assignments WHERE session_id='cli-same-id'")
    assert len(rows) == 1 and int(rows[0]["revision"]) >= 3


@pytest.mark.asyncio
async def test_stopped_v2_restart_keeps_ownership_when_acp_attach_fails_after_actor_ensure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ACP attachment fails after actor.ensure() starts the host, placement ownership stays held."""
    from test_core_v2_routes import _make_v2_client

    target_dir = tmp_path / "v2-attach-fail-after-ensure"
    target_dir.mkdir()
    host = local_machine_key()
    client, facade, _transport, _drivers = _make_v2_client(tmp_path, monkeypatch)
    try:
        db = facade._legacy_db()
        assert db is not None
        target = SpawnTarget(type="local", cwd=str(target_dir), project="example", explicit_cwd=True)
        v1 = await facade.start_session(target, agent_name="example", use_core_v2=True)
        sid = v1.session_id
        await facade.stop_session(sid)
        row_stop = db.get_session(sid)
        assert row_stop is not None and row_stop["status"] == "stopped"

        async def _fail_acp_connect(*_args: Any, **_kwargs: Any) -> str:
            raise RuntimeError("acp attach failed after host started")

        monkeypatch.setattr(facade, "_connect_driver_if_supported", _fail_acp_connect)
        with pytest.raises(RuntimeError, match="acp attach failed after host started"):
            await facade.start_session(target, agent_name="example", session_id=sid, use_core_v2=True)

        # Engine-owned actor is running, so SQLite row stays active and competing CLI is refused!
        actor = facade._engine.get_actor(sid)
        assert actor is not None and actor.snapshot().state.value != "stopped"
        row_after = db.get_session(sid)
        assert row_after is not None and row_after["status"] != "stopped"
        assert db.register_live_session(
            session_id="cli-racer-after-attach-fail", machine=host, cwd=str(target_dir),
            worktree_id=None, repo="example", branch="main", pid=9938, role="worker", now=time.time(),
        ) == "reserved"
    finally:
        client.__exit__(None, None, None)



def test_v2_handoff_end_successor_allows_new_key_and_avoids_repeated_dir_key_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ending a V2 handoff successor frees placement despite stopped predecessor; V2 creates reuse cached/persisted dir keys."""
    import asyncio
    import threading
    import agent_bridge.placement_admission as pa
    from agent_bridge.placement_locality import verify_stale_cli_heads_async
    from agent_bridge.worktree_head import HeadInfo
    from test_core_v2_routes import _make_v2_client

    dir_ho = tmp_path / "v2-handoff-end"
    dir_ho.mkdir()
    client, facade, _transport, _drivers = _make_v2_client(tmp_path, monkeypatch)
    try:
        # 1. Handoff A -> B -> explicitly end B -> new-key create in same directory MUST succeed!
        r1 = client.post(
            "/api/v1/sessions/workspace-creations",
            json={"creation_key": "k-ho-a", "caller_id": "k-ho-a", "target_dir": str(dir_ho)},
        )
        assert r1.status_code == 200, r1.text
        sid_a = r1.json()["session_id"]
        succ = asyncio.run(facade.handoff_session(sid_a, reason="rotate"))
        sid_b = succ.session_id
        asyncio.run(facade.end_session(sid_b, force=True))
        r_new = client.post(
            "/api/v1/sessions/workspace-creations",
            json={"creation_key": "k-ho-fresh", "caller_id": "k-ho-fresh", "target_dir": str(dir_ho)},
        )
        assert r_new.status_code == 200, r_new.text

        # 2. Retained stopped local V2 records do not trigger repeated _dir_keys() FS probes on new creates.
        retained_dirs: list[Path] = []
        for idx in range(5):
            d = tmp_path / f"v2-retained-{idx}"
            d.mkdir()
            retained_dirs.append(d)
            rr = client.post(
                "/api/v1/sessions/workspace-creations",
                json={"creation_key": f"k-ret-{idx}", "caller_id": f"k-ret-{idx}", "target_dir": str(d)},
            )
            assert rr.status_code == 200, rr.text
            asyncio.run(facade.stop_session(rr.json()["session_id"]))

        probed: list[str] = []
        real_dir_keys = pa._dir_keys

        def _counting_dir_keys(raw: str | None) -> frozenset[str]:
            if raw:
                probed.append(str(raw))
            return real_dir_keys(raw)

        monkeypatch.setattr(pa, "_dir_keys", _counting_dir_keys)
        fresh_v2 = tmp_path / "v2-brand-new"
        fresh_v2.mkdir()
        r_probe = client.post(
            "/api/v1/sessions/workspace-creations",
            json={"creation_key": "k-probe-1", "caller_id": "k-probe-1", "target_dir": str(fresh_v2)},
        )
        assert r_probe.status_code == 200, r_probe.text
        assert not any("v2-retained-" in p for p in probed), probed

        # 3. verify_stale_cli_heads_async runs resolve_head off the event loop and reuses head_cache.
        loop_tid = threading.get_ident()
        observed_tids: list[int] = []

        def _record_tid(_wid: str) -> HeadInfo:
            observed_tids.append(threading.get_ident())
            return HeadInfo(active=False, occupied=False, tracked=True)

        monkeypatch.setattr("agent_bridge.worktree_head.resolve_head", _record_tid)
        cache: dict[str, Any] = {}
        asyncio.run(verify_stale_cli_heads_async({"wt-offloop": {"cli-stale"}}, head_cache=cache))
        assert len(observed_tids) == 1 and observed_tids[0] != loop_tid
        asyncio.run(verify_stale_cli_heads_async({"wt-offloop": {"cli-stale"}}, head_cache=cache))
        assert len(observed_tids) == 1
    finally:
        client.__exit__(None, None, None)


def test_v2_handoff_reserves_placement_before_launch_awaits_surviving_predecessor_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pausing V2 handoff successor startup while predecessor stops keeps placement reserved against CLI."""
    import asyncio
    from test_core_v2_routes import _make_v2_client

    dir_ho = tmp_path / "v2-handoff-pause"
    dir_ho.mkdir()
    host = local_machine_key()
    client, facade, _transport, _drivers = _make_v2_client(tmp_path, monkeypatch)
    try:
        db = facade._legacy_db()
        assert db is not None
        r1 = client.post(
            "/api/v1/sessions/workspace-creations",
            json={"creation_key": "k-ho-pause", "caller_id": "k-ho-pause", "target_dir": str(dir_ho)},
        )
        assert r1.status_code == 200, r1.text
        sid_a = r1.json()["session_id"]

        async def _drive() -> None:
            entered = asyncio.Event()
            release = asyncio.Event()
            real_start = facade.start_session

            async def _paused_start(*args: Any, **kwargs: Any) -> Any:
                entered.set()
                await release.wait()
                return await real_start(*args, **kwargs)

            monkeypatch.setattr(facade, "start_session", _paused_start)
            ho_task = asyncio.create_task(facade.handoff_session(sid_a, reason="rotate", seed=False))
            await entered.wait()
            # Predecessor stops while successor launch is still paused!
            await facade.stop_session(sid_a)
            # Successor's pre-launch reservation (with placement_replaces) MUST still refuse CLI!
            assert db.register_live_session(
                session_id="cli-race-handoff", machine=host, cwd=str(dir_ho),
                worktree_id=None, repo="example", branch="main", pid=9998, role="worker", now=time.time(),
            ) == "reserved"
            release.set()
            succ = await ho_task
            assert succ.session_id != sid_a
            # After handoff completes, CLI is still refused by the active successor.
            assert db.register_live_session(
                session_id="cli-race-handoff", machine=host, cwd=str(dir_ho),
                worktree_id=None, repo="example", branch="main", pid=9998, role="worker", now=time.time() + 1,
            ) == "reserved"

        asyncio.run(_drive())
    finally:
        client.__exit__(None, None, None)


def test_background_reattach_enforces_placement_admission_both_orders_and_passive_scan_readonly(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Active background reattach checks/restores placement in both orders; passive claim_hosts=False stays read-only."""
    import asyncio
    from agent_bridge.session_host.host_index import HostIndex, HostRecord
    from agent_bridge.session_state import publish
    from agent_bridge.session_status import SessionStatus

    host = local_machine_key()
    now = time.time()

    def _make_rehydrated_mgr(sub: str, sid: str) -> tuple[SessionManager, Path, HostRecord]:
        import os

        work_dir = tmp_path / sub
        work_dir.mkdir()
        target = SpawnTarget(type="local", cwd=str(work_dir), project="example", explicit_cwd=True)
        tmp_db.create_session(
            sid, sid, "example", str(work_dir), "local", "stopped", now,
            target_json=target.to_json(),
            placement_explicit_dir=norm_path(str(work_dir)),
            background_recovery_enabled=True,
        )
        tmp_db.execute_write("UPDATE sessions SET acp_session_id=? WHERE id=?", (f"acp-{sid}", sid))
        idx = HostIndex(tmp_path / f"hosts-{sub}" / "index.json")
        rec = HostRecord(
            session_id=sid, port=49_990, host_pid=os.getpid(), child_pid=os.getpid(), boundary="local",
        )
        idx.register(rec)
        mgr = SessionManager(tmp_db)
        mgr._host_index = idx
        monkeypatch.setattr(mgr, "_rec_child_alive", lambda _r: True)
        return mgr, work_dir, rec

    # Order A: CLI registers while session is STOPPED -> active background reattach refuses and keeps STOPPED!
    mgr_a, dir_a, _rec_a = _make_rehydrated_mgr("bg-order-a", "sess-bg-a")
    assert tmp_db.register_live_session(
        session_id="cli-bg-a", machine=host, cwd=str(dir_a),
        worktree_id=None, repo="example", branch="main", pid=9981, role="worker", now=now + 1,
    ) == "live"
    reattach_calls_a: list[str] = []

    async def _fake_reattach_a(_rec: Any, sess: Any, **kwargs: Any) -> bool:
        reattach_calls_a.append(sess.session_id)
        publish(sess, status=kwargs.get("new_status", SessionStatus.IDLE))
        return True

    monkeypatch.setattr(mgr_a, "_reattach_one", _fake_reattach_a)
    assert asyncio.run(mgr_a.reattach_session_hosts(claim_hosts=True)) == 0
    assert reattach_calls_a == []
    assert mgr_a._sessions["sess-bg-a"].status == SessionStatus.STOPPED

    # Order B: Active background reattach runs first -> publishes IDLE & restores ownership -> CLI refused reserved!
    mgr_b, dir_b, _rec_b = _make_rehydrated_mgr("bg-order-b", "sess-bg-b")

    async def _fake_reattach_b(_rec: Any, sess: Any, **kwargs: Any) -> bool:
        publish(sess, status=kwargs.get("new_status", SessionStatus.IDLE))
        tmp_db.update_session_status(sess.session_id, SessionStatus.IDLE.value, time.time())
        return True

    monkeypatch.setattr(mgr_b, "_reattach_one", _fake_reattach_b)
    assert asyncio.run(mgr_b.reattach_session_hosts(claim_hosts=True)) == 1
    assert mgr_b._sessions["sess-bg-b"].status == SessionStatus.IDLE
    assert tmp_db.register_live_session(
        session_id="cli-bg-b", machine=host, cwd=str(dir_b),
        worktree_id=None, repo="example", branch="main", pid=9982, role="worker", now=now + 2,
    ) == "reserved"

    # Order C: Passive cutover scan (claim_hosts=False) stays read-only and never writes placement ownership.
    mgr_c, dir_c, _rec_c = _make_rehydrated_mgr("bg-passive", "sess-bg-c")

    async def _fake_reattach_c(_rec: Any, _sess: Any, **_kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(mgr_c, "_reattach_one", _fake_reattach_c)
    assert asyncio.run(mgr_c.reattach_session_hosts(claim_hosts=False)) == 0
    assert tmp_db.register_live_session(
        session_id="cli-bg-c", machine=host, cwd=str(dir_c),
        worktree_id=None, repo="example", branch="main", pid=9983, role="worker", now=now + 3,
    ) == "live"


def test_nested_repo_init_at_managed_execution_dir_blocks_cli_registration(
    tmp_path: Path, tmp_db: Database,
) -> None:
    """Initializing a nested .git directly at a managed session's target_dir still blocks directory-only CLI registration."""
    parent_repo = tmp_path / "outer-repo"
    sub_dir = parent_repo / "sub-exec"
    sub_dir.mkdir(parents=True)
    subprocess.run(["git", "init", str(parent_repo)], check=True, capture_output=True)
    host = local_machine_key()
    now = time.time()

    # Managed session starts in /outer-repo/sub-exec; its canonical placement_dir is /outer-repo.
    parent_canon = norm_path(str(parent_repo))
    assert parent_canon is not None
    tmp_db.create_session(
        "sess-sub-exec", "sess-sub-exec", "example", str(sub_dir), "local", "idle", now,
        target_json=SpawnTarget(type="local", cwd=str(sub_dir), explicit_cwd=True).to_json(),
        placement_explicit_dir=parent_canon,
    )

    # Now a nested repository is initialized directly at /outer-repo/sub-exec.
    subprocess.run(["git", "init", str(sub_dir)], check=True, capture_output=True)

    # Directory-only CLI registration at /outer-repo/sub-exec MUST still be refused as reserved!
    assert tmp_db.register_live_session(
        session_id="cli-nested-sub", machine=host, cwd=str(sub_dir),
        worktree_id=None, repo=None, branch="main", pid=9984, role="worker", now=now + 10,
    ) == "reserved"

    # Descendant-overlap exemption: incumbent CLI at canonical anchor root continues heartbeating
    # cleanly (no KeyError/IndexError on registered_at) when an additional-anchor bridge runs in a subdir.
    anchor_repo = tmp_path / "anchor-desc-repo"
    anchor_sub = anchor_repo / "nested-cwd"
    anchor_sub.mkdir(parents=True)
    subprocess.run(["git", "init", str(anchor_repo)], check=True, capture_output=True)
    anchor_canon = norm_path(str(anchor_repo))
    assert anchor_canon is not None
    assert tmp_db.register_live_session(
        session_id="cli-anchor-incumbent", machine=host, cwd=str(anchor_repo),
        worktree_id="desc@anchor", repo="desc", branch="main", pid=9985, role="worker", now=now,
    ) == "live"
    tmp_db.create_session(
        "add-anchor-sub", "add-anchor-sub", "desc", str(anchor_sub), "local", "idle", now + 1,
        target_json=SpawnTarget(
            type="local", cwd=str(anchor_sub), project="desc",
            worktree_id="desc@anchor", explicit_cwd=True,
        ).to_json(),
        placement_worktree_id="desc@anchor",
        placement_anchor_dir=anchor_canon,
        allow_additional_anchor=True,
    )
    assert tmp_db.register_live_session(
        session_id="cli-anchor-incumbent", machine=host, cwd=str(anchor_repo),
        worktree_id="desc@anchor", repo="desc", branch="main", pid=9985, role="worker", now=now + 30,
    ) == "live"
    assert tmp_db.register_live_session(
        session_id="cli-anchor-newcomer", machine=host, cwd=str(anchor_repo),
        worktree_id="desc@anchor", repo="desc", branch="main", pid=9986, role="worker", now=now + 31,
    ) == "reserved"


def test_app_install_scoped_registries_classic_resync_and_offloop_anchor_head(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """App-footprint repos.yaml/projects.yaml resolution, classic resync placement guard, and off-loop anchor head reuse."""
    import asyncio
    import threading
    from types import SimpleNamespace
    import yaml

    from agent_bridge import install_paths
    from agent_bridge.session_start_models import StartSessionRequest
    from agent_bridge.placement_admission import (
        load_repo_worktree_capabilities,
        resolve_repo_worktree_capability,
    )
    from agent_bridge.placement_locality import enforce_anchor_policy_async
    from agent_bridge.routes.sessions import _enforce_worktree_head_guard
    from agent_bridge.session_status import SessionStatus
    from agent_bridge.worktree_head import HeadInfo

    # 1. Application-footprint registry directory (without env overrides) resolves both repos.yaml and projects.yaml!
    app_install_dir = tmp_path / ".copilot-extensions" / "apps" / "agent-bridge"
    reg_dir = tmp_path / ".copilot-extensions" / "registry"
    app_install_dir.mkdir(parents=True)
    reg_dir.mkdir(parents=True)
    (reg_dir / "repos.yaml").write_text(
        yaml.safe_dump({"repos": {"app-singleton": {"class": "singleton"}}}),
        encoding="utf-8",
    )
    (reg_dir / "projects.yaml").write_text(
        yaml.safe_dump({"projects": {"app-wt-proj": {"supports_worktrees": True}}}),
        encoding="utf-8",
    )
    monkeypatch.delenv("AGENT_WORKTREES_REPOS_YAML", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_PROJECTS_YAML", raising=False)
    monkeypatch.setattr(install_paths, "install_dir", lambda: app_install_dir)
    monkeypatch.setattr(install_paths, "uses_application_install_dir", lambda _p: True)

    caps = load_repo_worktree_capabilities()
    assert caps.get("app-singleton") is False
    assert resolve_repo_worktree_capability("app-singleton") is False
    assert resolve_repo_worktree_capability("app-wt-proj") is True

    # 2. Classic resync enforces placement admission in both registration orders.
    host = local_machine_key()
    now = time.time()

    def _make_stopped_resync_mgr(sub: str, sid: str) -> tuple[SessionManager, Path]:
        d = tmp_path / sub
        d.mkdir()
        target = SpawnTarget(type="local", cwd=str(d), project="example", explicit_cwd=True)
        tmp_db.create_session(
            sid, sid, "example", str(d), "local", "stopped", now,
            target_json=target.to_json(),
            placement_explicit_dir=norm_path(str(d)),
        )
        tmp_db.execute_write("UPDATE sessions SET acp_session_id=? WHERE id=?", (f"acp-{sid}", sid))
        mgr = SessionManager(tmp_db)
        monkeypatch.setattr(
            "agent_bridge.hosting_policy.require_session_hosting",
            AsyncMock(return_value=None),
        )
        return mgr, d

    # Order A: CLI registered while stopped -> classic resync refuses placement_assigned BEFORE teardown/relaunch!
    mgr_ra, dir_ra = _make_stopped_resync_mgr("resync-a", "sess-resync-a")
    assert tmp_db.register_live_session(
        session_id="cli-resync-a", machine=host, cwd=str(dir_ra),
        worktree_id=None, repo="example", branch="main", pid=9971, role="worker", now=now + 1,
    ) == "live"
    with pytest.raises(PlacementAdmissionError) as ra_blocked:
        asyncio.run(mgr_ra.resync_session("sess-resync-a"))
    assert ra_blocked.value.code == "placement_assigned"

    # Order B: Classic resync succeeds end-to-end -> restores placement ownership so subsequent CLI is refused reserved!
    mgr_rb, dir_rb = _make_stopped_resync_mgr("resync-b", "sess-resync-b")
    import agent_bridge.session_manager as sm_mod
    import agent_bridge.session_resume as sr_mod

    fake_client = SimpleNamespace(
        load_session=AsyncMock(return_value=None),
        shutdown=AsyncMock(return_value=None),
        on_event=None,
        is_running=True,
        pid=None,
    )
    monkeypatch.setattr(sm_mod, "spawn", AsyncMock(return_value=SimpleNamespace(proc=object())))
    monkeypatch.setattr(sm_mod, "AcpClient", lambda **_k: fake_client)
    monkeypatch.setattr(sr_mod, "start_client", AsyncMock(return_value=None))
    asyncio.run(mgr_rb.resync_session("sess-resync-b"))
    assert mgr_rb._sessions["sess-resync-b"].status == SessionStatus.IDLE
    assert tmp_db.register_live_session(
        session_id="cli-resync-b", machine=host, cwd=str(dir_rb),
        worktree_id=None, repo="example", branch="main", pid=9972, role="worker", now=now + 2,
    ) == "reserved"

    # 3. enforce_anchor_policy_async offloads resolve_head off the event loop and reuses route head_cache.
    anchor_d = tmp_path / "anchor-offloop"
    anchor_d.mkdir()
    loop_tid = threading.get_ident()
    head_tids: list[int] = []

    def _rec_anchor_head(_wid: str) -> HeadInfo:
        head_tids.append(threading.get_ident())
        return HeadInfo(active=False, occupied=False, tracked=True)

    monkeypatch.setattr("agent_bridge.worktree_head.resolve_head", _rec_anchor_head)
    req_anc = StartSessionRequest(
        agent="example", target_dir=str(anchor_d), worktree_id="example@anchor",
        anchor_direct=True, anchor_break_glass="direct-anchor",
    )
    tgt_anc = SpawnTarget(
        type="local", cwd=str(anchor_d), project="example",
        worktree_id="example@anchor", explicit_cwd=True,
    )
    mgr_anc = SessionManager(tmp_db)
    res_anc = SimpleNamespace(
        agents={
            "example": SimpleNamespace(
                cwd=str(anchor_d), type="local", project="example",
                supports_worktrees=True, host=None, codespace=None, container=None,
            ),
        },
    )
    cache_anc: dict[str, Any] = {}
    asyncio.run(enforce_anchor_policy_async(req_anc, tgt_anc, res_anc, mgr_anc, agent_name="example", head_cache=cache_anc))
    assert len(head_tids) == 1 and head_tids[0] != loop_tid
    # Route head guard populating cache_anc avoids any duplicate resolve_head call in enforce_anchor_policy_async!
    cache_reused: dict[str, Any] = {}
    _enforce_worktree_head_guard("example@anchor", mgr_anc, head_cache=cache_reused)
    assert len(head_tids) == 2
    asyncio.run(enforce_anchor_policy_async(req_anc, tgt_anc, res_anc, mgr_anc, agent_name="example", head_cache=cache_reused))
    assert len(head_tids) == 2











