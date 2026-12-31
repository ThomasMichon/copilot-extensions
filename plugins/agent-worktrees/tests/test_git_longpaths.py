from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import git_longpaths, git_ops

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is required")


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "global.gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setattr(git_longpaths, "applies", lambda: True)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    return repo


def _local(repo: Path) -> str:
    result = subprocess.run(
        ["git", "config", "--local", "--get", "core.longpaths"], cwd=repo,
        capture_output=True, text=True, check=False,
    )
    return result.stdout.strip()


def test_sets_local_value_when_unset(repository: Path) -> None:
    assert git_longpaths.ensure_repository(repository) == "set"
    assert _local(repository) == "true"
    assert git_longpaths.ensure_repository(repository) == "present"


def test_preserves_explicit_global_false(repository: Path, tmp_path: Path) -> None:
    (tmp_path / "global.gitconfig").write_text("[core]\n\tlongpaths = false\n", encoding="utf-8")
    assert git_longpaths.ensure_repository(repository) == "present"
    assert _local(repository) == ""


def test_does_not_write_into_enclosing_repository(repository: Path) -> None:
    child = repository / "sub"
    child.mkdir()
    assert git_longpaths.ensure_repository(child) == "missing"
    assert _local(repository) == ""


def test_ignores_inherited_repository_selectors(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = tmp_path / "other"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repository))
    assert git_longpaths.ensure_repository(repository) == "set"
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_WORK_TREE")
    assert _local(repository) == "true"
    assert _local(other) == ""


def test_non_windows_is_a_no_op(repository: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_longpaths, "applies", lambda: False)
    assert git_longpaths.invocation_args() == []
    assert git_longpaths.ensure_repository(repository) == "not-windows"
    assert _local(repository) == ""


def test_create_worktree_enables_long_paths(repository: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, ...]] = []

    def ensure(path: str | Path) -> str:
        calls.append(("ensure", path))
        return "set"

    def fake_git(*args: str, **_kwargs: Any) -> None:
        calls.append(args)

    monkeypatch.setattr(git_longpaths, "ensure_repository", ensure)
    monkeypatch.setattr(git_ops, "git", fake_git)
    git_ops.create_worktree(str(repository), "wt", "branch", "origin/main")
    assert calls[0] == ("ensure", str(repository))
    assert calls[1][:4] == ("-c", "core.longpaths=true", "worktree", "add")


def _init_long_path_knowledge_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, harness_id: str,
) -> tuple[Path, Path, Path, Path]:
    """Create a real Git anchor whose paired `-k` checkout path crosses 260 chars."""
    global_cfg = tmp_path / "global.gitconfig"
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    anchor = tmp_path / "knowledge"
    anchor.mkdir(parents=True, exist_ok=True)
    wt_root = tmp_path / "knowledge.worktrees"
    knowledge_wt = wt_root / f"{harness_id}-k"
    # Build a repo-relative path that guarantees len(knowledge_wt / rel) >= 265
    # while keeping each directory component well under NTFS's 255-char segment limit.
    prefix_len = len(str(knowledge_wt)) + 1
    needed = max(185, 268 - prefix_len)
    segments: list[str] = []
    remaining = needed
    index = 0
    while remaining > 45:
        seg = f"nested-evidence-dir-{index:02d}-" + ("x" * 16)
        segments.append(seg)
        remaining -= len(seg) + 1
        index += 1
    filename = f"payload-{'y' * max(8, remaining - 12)}.txt"
    rel_path = Path(*segments, filename)
    expected_file = knowledge_wt / rel_path
    assert len(str(expected_file)) >= 260

    subprocess.run(["git", "init", "-q", "-b", "main", str(anchor)], check=True)
    # Create the tracked file via -c core.longpaths=true only for setup so the
    # anchor repository itself has NO local core.longpaths config.
    target_in_anchor = anchor / rel_path
    if sys.platform == "win32":
        long_anchor_file = Path("\\\\?\\" + str(target_in_anchor.resolve()))
        long_anchor_file.parent.mkdir(parents=True, exist_ok=True)
        long_anchor_file.write_text("long-path knowledge payload\n", encoding="utf-8")
    else:
        target_in_anchor.parent.mkdir(parents=True, exist_ok=True)
        target_in_anchor.write_text("long-path knowledge payload\n", encoding="utf-8")
    subprocess.run(
        ["git", "-c", "core.longpaths=true", "add", rel_path.as_posix()],
        cwd=anchor, check=True,
    )
    subprocess.run(
        [
            "git", "-c", "core.longpaths=true",
            "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-q", "-m", "add long path",
        ],
        cwd=anchor, check=True,
    )
    subprocess.run(["git", "remote", "add", "origin", str(anchor)], cwd=anchor, check=True)
    subprocess.run(["git", "fetch", "-q", "origin", "main"], cwd=anchor, check=True)
    assert _local(anchor) == ""
    return anchor, knowledge_wt, expected_file, global_cfg


def test_paired_knowledge_carve_succeeds_at_windows_long_path_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real paired-knowledge carve crosses >=260 chars with repo-scoped longpaths."""
    from agent_worktrees import (
        activity, config as cfg, paired_retained_checkout, permissions,
        promoted_footprint_overlay, repos as repos_mod, state_root as state_root_mod,
        tracking, worktree_creation,
    )

    harness_id = "long-path-harness-20261226-123456-ab12"
    monkeypatch.delenv("AGENT_WORKTREES_NO_PAIR", raising=False)
    anchor, knowledge_wt, expected_file, global_cfg = _init_long_path_knowledge_anchor(
        tmp_path, monkeypatch, harness_id=harness_id,
    )

    if sys.platform == "win32":
        # Prove on real Windows Git that an unconfigured worktree add fails at >=260 chars.
        probe_wt = tmp_path / "knowledge.worktrees" / f"{harness_id}-probe"
        probe_wt.parent.mkdir(parents=True, exist_ok=True)
        probe = subprocess.run(
            ["git", "worktree", "add", str(probe_wt), "-b", "worktree/probe-longpath", "origin/main"],
            cwd=anchor, capture_output=True, text=True, check=False,
        )
        assert probe.returncode != 0, "Expected plain Windows git worktree add to fail at >=260 chars"
        subprocess.run(
            ["git", "-c", "core.longpaths=true", "worktree", "remove", "--force", str(probe_wt)],
            cwd=anchor, capture_output=True, check=False,
        )
        subprocess.run(["git", "worktree", "prune"], cwd=anchor, capture_output=True, check=False)
        subprocess.run(
            ["git", "branch", "-D", "worktree/probe-longpath"],
            cwd=anchor, capture_output=True, check=False,
        )
        assert _local(anchor) == ""

    projects_root = tmp_path / "projects"
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: projects_root / (name or "harness"))
    harness_anchor = tmp_path / "harness"
    harness_anchor.mkdir()
    config = cfg.Config(
        srcroot=str(tmp_path),
        machine="test",
        platform=cfg.detect_platform(),
        repo_name="harness",
        knowledge_repo="knowledge",
        auto_fast_forward=False,
        repos={
            "harness": cfg.RepoConfig(
                anchor=str(harness_anchor),
                worktree_root=str(tmp_path / "harness.worktrees"),
                default_branch="main",
            ),
        },
    )
    knowledge_config = cfg.Config(
        srcroot=str(tmp_path),
        machine="test",
        platform=cfg.detect_platform(),
        repo_name="knowledge",
        auto_fast_forward=False,
        repos={
            "knowledge": cfg.RepoConfig(
                anchor=str(anchor),
                worktree_root=str(tmp_path / "knowledge.worktrees"),
                default_branch="main",
            ),
        },
    )
    monkeypatch.setattr(
        cfg, "load_config",
        lambda config_file=None, *, project=None, **kw: (
            knowledge_config if project == "knowledge" else config
        ),
    )
    monkeypatch.setattr(
        cfg, "load_project_config",
        lambda project, **kw: knowledge_config if project == "knowledge" else config,
    )
    monkeypatch.setattr(
        state_root_mod, "resolve_state_root",
        lambda c, cwd=None: state_root_mod.StateRoot(
            repo="knowledge", path=str(anchor), source="knowledge_repo",
            stateless=True, requires_external=True, bound=True, error=None,
        ),
    )
    entry = repos_mod.RepoEntry(
        name="knowledge", repo_class="worktree", remote="origin", default_branch="main",
        paths={cfg.detect_platform(): str(anchor)},
    )
    monkeypatch.setattr(repos_mod, "find_repo", lambda name: entry if name == "knowledge" else None)
    monkeypatch.setattr(permissions, "ensure_trusted_folder", lambda *a, **k: False)
    monkeypatch.setattr(permissions, "clone_permissions", lambda *a, **k: False)
    monkeypatch.setattr(permissions, "ensure_extension_permission_approvals", lambda *a, **k: False)
    monkeypatch.setattr(promoted_footprint_overlay, "sync_checkout_overlay", lambda *a, **k: {})
    monkeypatch.setattr(activity, "log_event", lambda *a, **k: None)

    stamp = worktree_creation._carve_paired_knowledge(
        config,
        harness_id=harness_id,
        timestamp="20261226-123456",
        suffix="ab12",
        plat=cfg.detect_platform(),
        plat_short="win" if cfg.detect_platform() == "windows" else cfg.detect_platform(),
    )
    assert stamp is not None
    assert stamp["pair_kind"] == "worktree"
    assert stamp["pair_role"] == "harness"
    assert str(stamp["pair_ref"]).endswith(f"/{harness_id}-k")

    read_target = Path("\\\\?\\" + str(expected_file.resolve())) if sys.platform == "win32" else expected_file
    assert read_target.is_file()
    assert read_target.read_text(encoding="utf-8") == "long-path knowledge payload\n"

    k_records = tracking.list_records(tracking_path=projects_root / "knowledge" / "worktrees")
    assert len(k_records) == 1 and k_records[0].worktree_id == f"{harness_id}-k"
    assert Path(k_records[0].worktree_path).resolve() == knowledge_wt.resolve()

    if sys.platform == "win32":
        assert _local(anchor) == "true"
    assert not global_cfg.exists() or "longpaths" not in global_cfg.read_text(encoding="utf-8")

    # Also prove recovery's paired_retained_checkout.create succeeds at >=260 chars via
    # invocation-local -c core.longpaths=true without touching local or global config under locks.
    recovery_anchor, recovery_wt, recovery_file, recovery_global = _init_long_path_knowledge_anchor(
        tmp_path / "recovery", monkeypatch, harness_id=f"{harness_id}-rec",
    )
    recovery_wt.parent.mkdir(parents=True, exist_ok=True)
    paired_retained_checkout.create(
        recovery_anchor, str(recovery_wt), f"worktree/{harness_id}-rec-k", "origin/main",
    )
    rec_read = Path("\\\\?\\" + str(recovery_file.resolve())) if sys.platform == "win32" else recovery_file
    assert rec_read.is_file()
    assert _local(recovery_anchor) == ""
    assert not recovery_global.exists() or "longpaths" not in recovery_global.read_text(encoding="utf-8")