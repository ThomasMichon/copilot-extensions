"""``remove-system`` on a tracking record truncated to 0 bytes."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_worktrees import config as cfg
from agent_worktrees import git_ops
from agent_worktrees import worktree_ops_cli as cli

SYSTEM_ID = "sys-config-reflect-20261203-172744-e6d4"


def _config(tmp_path: Path) -> cfg.Config:
    anchor = tmp_path / "anchor"
    anchor.mkdir(parents=True, exist_ok=True)
    return cfg.Config(
        srcroot=str(tmp_path), machine="machine", platform="windows", repo_name="demo",
        repos={"demo": cfg.RepoConfig(
            anchor=str(anchor), remote="origin", default_branch="master",
            worktree_root=str(tmp_path / "worktree_root"),
        )},
    )


def _empty_record(tmp_path: Path, wt_id: str = SYSTEM_ID) -> Path:
    tracking_dir = tmp_path / "tracking"
    tracking_dir.mkdir()
    (tracking_dir / f"{wt_id}.yaml").write_bytes(b"")
    return tracking_dir


def _args(wt_id: str = SYSTEM_ID) -> argparse.Namespace:
    return argparse.Namespace(worktree_id=wt_id, json=True)


def test_removes_empty_system_record_without_checkout(tmp_path: Path) -> None:
    tracking_dir = _empty_record(tmp_path)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.git_ops.list_worktree_paths", return_value=[]), \
         patch("agent_worktrees.activity.log_event"), \
         patch("agent_worktrees.output._json_output") as json_output:
        result = cli.cmd_remove_system(_args())

    assert result == 0
    assert json_output.call_args.args[0]["empty_record"] is True
    assert not (tracking_dir / f"{SYSTEM_ID}.yaml").exists()


def test_retains_empty_record_while_checkout_remains(tmp_path: Path) -> None:
    tracking_dir = _empty_record(tmp_path)
    config = _config(tmp_path)
    checkout = Path(config.repos["demo"].worktree_root) / SYSTEM_ID

    with patch("agent_worktrees.config.load_config", return_value=config), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch(
             "agent_worktrees.git_ops.list_worktree_paths", return_value=[checkout],
         ) as probe, \
         patch("agent_worktrees.output._json_error", return_value=1) as json_error:
        result = cli.cmd_remove_system(_args())

    assert result == 1
    message = json_error.call_args.args[0]
    assert str(checkout) in message
    assert "remove --force" not in message
    assert probe.call_args.kwargs["isolated_repository"] is True
    assert (tracking_dir / f"{SYSTEM_ID}.yaml").exists()


def test_refuses_empty_non_system_record(tmp_path: Path) -> None:
    tracking_dir = _empty_record(tmp_path, "managed-1")

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.output._json_error", return_value=1):
        result = cli.cmd_remove_system(_args("managed-1"))

    assert result == 1
    assert (tracking_dir / "managed-1.yaml").exists()


def test_retains_empty_record_when_checkout_probe_fails(tmp_path: Path) -> None:
    tracking_dir = _empty_record(tmp_path)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch(
             "agent_worktrees.git_ops.list_worktree_paths",
             side_effect=git_ops.GitError(["git"], 128, "not a git repository"),
         ), \
         patch("agent_worktrees.output._json_error", return_value=1):
        result = cli.cmd_remove_system(_args())

    assert result == 1
    assert (tracking_dir / f"{SYSTEM_ID}.yaml").exists()


def test_retains_record_registered_through_symlinked_root(tmp_path: Path) -> None:
    tracking_dir = _empty_record(tmp_path)
    config = _config(tmp_path)
    physical_root = tmp_path / "physical_root"
    physical_root.mkdir()
    try:
        os.symlink(physical_root, config.repos["demo"].worktree_root, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unsupported")

    with patch("agent_worktrees.config.load_config", return_value=config), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch(
             "agent_worktrees.git_ops.list_worktree_paths",
             return_value=[physical_root / SYSTEM_ID],
         ), \
         patch("agent_worktrees.output._json_error", return_value=1):
        result = cli.cmd_remove_system(_args())

    assert result == 1
    assert (tracking_dir / f"{SYSTEM_ID}.yaml").exists()
