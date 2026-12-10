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
