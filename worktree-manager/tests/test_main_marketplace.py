"""Tests for worktree_manager.main_marketplace."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from worktree_manager import main_marketplace, promoted_footprint
from worktree_manager.runtime_source import ResolvedSource
from worktree_manager.runtime_source_config import RuntimeSource


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return res.stdout.strip()


def _make_promoted_repo(
    tmp_path: Path,
    *,
    role_version_1: str = "0.8.2-dev1",
    role_version_2: str = "0.8.3-dev1",
) -> tuple[Path, tuple[str, str], tuple[str, str]]:
    repo = tmp_path / "ce-main-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")

    # Seed base main commit.
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "seed main")
    main_before_1 = _git(repo, "rev-parse", "HEAD")

    def _commit_promotion(main_before: str, dev_head: str, roles_version: str, *, extra_file: str | None = None) -> tuple[str, str]:
        mp_dir = repo / ".github" / "plugin"
        mp_dir.mkdir(parents=True, exist_ok=True)
        (mp_dir / "marketplace.json").write_text(
            json.dumps({
                "name": "copilot-extensions",
                "plugins": [
                    {"name": "agent-roles", "source": "plugins/agent-roles"},
                    {"name": "efforts", "source": "plugins/efforts"},
                ],
            }),
            encoding="utf-8",
        )
        roles_dir = repo / "plugins" / "agent-roles"
        roles_dir.mkdir(parents=True, exist_ok=True)
        (roles_dir / "plugin.json").write_text(
            json.dumps({"name": "agent-roles", "version": roles_version}),
            encoding="utf-8",
        )
        efforts_dir = repo / "plugins" / "efforts"
        efforts_dir.mkdir(parents=True, exist_ok=True)
        (efforts_dir / "plugin.json").write_text(
            json.dumps({"name": "efforts", "version": "0.1.0-dev1"}),
            encoding="utf-8",
        )
        stale_path = roles_dir / "stale.txt"
        if extra_file is not None:
            stale_path.write_text(extra_file, encoding="utf-8")
        elif stale_path.exists():
            stale_path.unlink()
        (repo / promoted_footprint.PIPELINE_STATE_PATH).write_text(
            json.dumps({
                "schema": promoted_footprint.PIPELINE_STATE_SCHEMA,
                "version": 1,
                "last_promotion": {
                    "dev_head": dev_head,
                    "main_before": main_before,
                    "release_id": dev_head,
                    "tag": f"promote-dev-{dev_head}",
                },
            }),
            encoding="utf-8",
        )
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", f"promote {roles_version}")
        return _git(repo, "rev-parse", "HEAD"), _git(repo, "rev-parse", "HEAD^{tree}")

    c1 = _commit_promotion(main_before_1, "1" * 40, role_version_1, extra_file="v1-only\n")
    c2 = _commit_promotion(c1[0], "2" * 40, role_version_2, extra_file=None)
    return repo, c1, c2


def test_sync_main_marketplace_materializes_updates_and_prunes_stale_files(
    tmp_path: Path,
) -> None:
    repo, (c1, t1), (c2, t2) = _make_promoted_repo(tmp_path)
    suite_root = tmp_path / "suite"
    selection = RuntimeSource("main", repo=str(repo))

    target1 = main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c2, c2),
        suite_root=suite_root,
    )
    assert target1 == suite_root / "main-marketplace"
    assert not (target1 / ".git").exists()
    assert not (target1 / ".changefiles").exists()
    assert json.loads((target1 / "plugins" / "agent-roles" / "plugin.json").read_text(encoding="utf-8"))["version"] == "0.8.2-dev1"
    assert (target1 / "plugins" / "agent-roles" / "stale.txt").is_file()
    state1 = json.loads((suite_root / "main-marketplace-state.json").read_text(encoding="utf-8"))
    assert state1["commit"] == c1
    assert state1["tree"] == t1
    assert state1["dev_head"] == "1" * 40

    # Fast no-op when already at c1.
    assert main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c2, c2),
        suite_root=suite_root,
    ) == target1

    # Advancing to c2 updates plugins in place and removes stale files.
    target2 = main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c2, t2, c2, c2),
        suite_root=suite_root,
    )
    assert target2 == target1
    assert json.loads((target2 / "plugins" / "agent-roles" / "plugin.json").read_text(encoding="utf-8"))["version"] == "0.8.3-dev1"
    assert not (target2 / "plugins" / "agent-roles" / "stale.txt").exists()
    state2 = json.loads((suite_root / "main-marketplace-state.json").read_text(encoding="utf-8"))
    assert state2["commit"] == c2
    assert state2["dev_head"] == "2" * 40


def test_sync_main_marketplace_rejects_raw_dev_commit_with_changefiles(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "raw-dev"
    repo.mkdir()
    _git(repo, "init", "-b", "dev")
    (repo / ".changefiles").mkdir()
    (repo / ".changefiles" / "pending.json").write_text("{}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "raw dev")
    commit = _git(repo, "rev-parse", "HEAD")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    selection = RuntimeSource("main", repo=str(repo))

    with pytest.raises(promoted_footprint.PromotedFootprintError, match="raw source footprint"):
        main_marketplace.sync_main_marketplace(
            ResolvedSource(selection, repo, commit, tree, commit, commit),
            suite_root=tmp_path / "suite",
        )
    assert not (tmp_path / "suite" / "main-marketplace").exists()
