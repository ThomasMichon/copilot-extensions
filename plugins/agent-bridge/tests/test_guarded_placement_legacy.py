"""Regression tests for legacy pre-upgrade placement and anchor custody shapes."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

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


