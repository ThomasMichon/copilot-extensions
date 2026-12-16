"""Tests for sparse-checkout worktree creation, anchor inheritance, and persistence."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

import pytest

from agent_worktrees import (
    __main__ as main_mod,
    create_destination,
    git_ops,
    sparse_checkout,
    tracking,
    tracking_lifecycle,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
    )


def _make_sample_repo(tmp_path: Path, name: str = "anchor") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "AGENTS.md").write_text("# root guidance\n", encoding="utf-8")
    (repo / "root-only.txt").write_text("root\n", encoding="utf-8")
    for rel, body in (
        ("sub/a/file.txt", "a\n"),
        ("sub/b/other.txt", "b\n"),
        ("docs/a/spec.md", "# spec\n"),
    ):
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


class TestSparseValidation:
    def test_normalizes_slashes_and_deduplicates(self) -> None:
        paths = sparse_checkout.normalize_sparse_paths(
            ["sub/a/", "sub\\a", "docs/a/"]
        )
        assert paths == ("sub/a", "docs/a")

    @pytest.mark.parametrize(
        "bad",
        [
            "", "   ", "/", "/sub/a", "\\project", ".", "..", "../escape",
            "sub/../other", "sub/./a", "C:/sub/a", r"\\server\share\a",
            "a\x00b", "sub/a\n", "sub/a\r", "\tsub/a",
        ],
    )
    def test_rejects_unsafe_paths(self, bad: str) -> None:
        with pytest.raises(ValueError):
            sparse_checkout.normalize_sparse_path(bad)

    def test_escapes_metacharacters_in_literal_no_cone_patterns(self) -> None:
        spec = sparse_checkout.SparseCheckoutSpec(
            mode="no-cone", paths=("apps/[id]", "apps/a*b", "apps/q?mark"),
        )
        assert spec.non_cone_patterns() == [
            r"/apps/\[id\]/",
            r"/apps/a\*b/",
            r"/apps/q\?mark/",
        ]

    def test_rejects_invalid_mode(self) -> None:
        with pytest.raises(ValueError, match="invalid sparse mode"):
            sparse_checkout.normalize_sparse_mode("partial")

    def test_sparse_mode_without_paths_rejected_on_full_anchor(self, tmp_path: Path) -> None:
        anchor = _make_sample_repo(tmp_path)
        with pytest.raises(ValueError, match="--sparse-mode requires at least one --sparse-path"):
            sparse_checkout.resolve_sparse_spec(anchor, sparse_mode="no-cone")


class TestSparseWorktreeGitIntegration:
    def test_full_anchor_to_no_cone_sparse_worktree_excludes_root_and_siblings(self, tmp_path: Path) -> None:
        anchor = _make_sample_repo(tmp_path)
        wt = tmp_path / "wt-no-cone"
        spec = sparse_checkout.resolve_sparse_spec(
            anchor, sparse_paths=["sub/a", "docs/a"], sparse_mode="no-cone",
        )
        assert spec == sparse_checkout.SparseCheckoutSpec(mode="no-cone", paths=("sub/a", "docs/a"))

        git_ops.create_worktree(anchor, str(wt), "worktree/sparse-a", "HEAD", sparse=spec)

        assert (wt / "sub" / "a" / "file.txt").is_file()
        assert (wt / "docs" / "a" / "spec.md").is_file()
        assert not (wt / "AGENTS.md").exists()
        assert not (wt / "root-only.txt").exists()
        assert not (wt / "sub" / "b" / "other.txt").exists()
        # Full anchor remains untouched and non-sparse.
        assert (anchor / "AGENTS.md").is_file()
        assert (anchor / "sub" / "b" / "other.txt").is_file()
        assert sparse_checkout.inspect_anchor_sparse(anchor) is None
        assert _git(wt, "status", "--porcelain").stdout.strip() == ""

    def test_full_anchor_to_cone_sparse_worktree_keeps_root_and_excludes_sibling(self, tmp_path: Path) -> None:
        anchor = _make_sample_repo(tmp_path)
        wt = tmp_path / "wt-cone"
        spec = sparse_checkout.resolve_sparse_spec(anchor, sparse_paths=["sub/a"])
        assert spec == sparse_checkout.SparseCheckoutSpec(mode="cone", paths=("sub/a",))

        git_ops.create_worktree(anchor, str(wt), "worktree/sparse-cone", "HEAD", sparse=spec)

        assert (wt / "AGENTS.md").is_file()
        assert (wt / "sub" / "a" / "file.txt").is_file()
        assert not (wt / "sub" / "b" / "other.txt").exists()
        assert not (wt / "docs" / "a" / "spec.md").exists()

    def test_sparse_anchor_inherits_no_cone_selection_exclusions_and_files_verbatim(self, tmp_path: Path) -> None:
        origin = _make_sample_repo(tmp_path, "origin")
        anchor = tmp_path / "sparse-anchor"
        _git(tmp_path, "clone", "--no-checkout", str(origin), str(anchor))
        subprocess.run(
            ["git", "sparse-checkout", "set", "--no-cone", "--stdin"],
            cwd=anchor, input="/sub/\n!/sub/b/\n/root-only.txt\n", text=True, check=True, capture_output=True,
        )
        _git(anchor, "checkout", "--quiet", "HEAD")

        inherited = sparse_checkout.resolve_sparse_spec(anchor)
        assert inherited == sparse_checkout.SparseCheckoutSpec(
            mode="no-cone", paths=(), raw_patterns=("/sub/", "!/sub/b/", "/root-only.txt"),
        )

        wt = tmp_path / "wt-inherited"
        git_ops.create_worktree(anchor, str(wt), "worktree/from-sparse", "HEAD", sparse=inherited)

        assert (wt / "sub" / "a" / "file.txt").is_file()
        assert (wt / "root-only.txt").is_file()
        assert not (wt / "AGENTS.md").exists()
        assert not (wt / "sub" / "b" / "other.txt").exists()
        assert _git(wt, "status", "--porcelain").stdout.strip() == ""

    def test_literal_brackets_in_no_cone_sparse_path_do_not_match_siblings(self, tmp_path: Path) -> None:
        anchor = _make_sample_repo(tmp_path)
        for rel in ("apps/[id]/page.ts", "apps/i/other.ts", "apps/d/other.ts"):
            p = anchor / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("export {};\n", encoding="utf-8")
        _git(anchor, "add", ".")
        _git(anchor, "commit", "-m", "add bracket paths")

        wt = tmp_path / "wt-brackets"
        spec = sparse_checkout.resolve_sparse_spec(anchor, sparse_paths=["apps/[id]"], sparse_mode="no-cone")
        git_ops.create_worktree(anchor, str(wt), "worktree/brackets", "HEAD", sparse=spec)

        assert (wt / "apps" / "[id]" / "page.ts").is_file()
        assert not (wt / "apps" / "i" / "other.ts").exists()
        assert not (wt / "apps" / "d" / "other.ts").exists()

    def test_root_only_cone_anchor_retains_sparse_metadata_and_root_files_only(self, tmp_path: Path) -> None:
        origin = _make_sample_repo(tmp_path, "origin")
        anchor = tmp_path / "root-only-anchor"
        _git(tmp_path, "clone", "--no-checkout", str(origin), str(anchor))
        _git(anchor, "sparse-checkout", "set", "--cone")
        _git(anchor, "checkout", "--quiet", "HEAD")

        inherited = sparse_checkout.resolve_sparse_spec(anchor, sparse_mode="cone")
        assert inherited == sparse_checkout.SparseCheckoutSpec(mode="cone", paths=())

        wt = tmp_path / "wt-root-only"
        git_ops.create_worktree(anchor, str(wt), "worktree/root-only", "HEAD", sparse=inherited)

        assert (wt / "AGENTS.md").is_file()
        assert (wt / "root-only.txt").is_file()
        assert not (wt / "sub" / "a" / "file.txt").exists()
        assert not (wt / "docs" / "a" / "spec.md").exists()

    def test_no_cone_unseeded_subtree_materializes_clean_empty_worktree(self, tmp_path: Path) -> None:
        anchor = _make_sample_repo(tmp_path)
        wt = tmp_path / "wt-unseeded"
        spec = sparse_checkout.SparseCheckoutSpec(mode="no-cone", paths=("sub/new-app",))

        git_ops.create_worktree(anchor, str(wt), "worktree/unseeded", "HEAD", sparse=spec)

        assert not (wt / "AGENTS.md").exists()
        assert not (wt / "sub" / "a" / "file.txt").exists()
        assert _git(wt, "status", "--porcelain").stdout.strip() == ""


class TestSparseRecordPersistenceAndCli:
    def test_record_yaml_roundtrip_and_dict_projection(self, tmp_path: Path) -> None:
        tracking_dir = tmp_path / "tracking"
        tracking_dir.mkdir()
        rec = tracking_lifecycle.create_new_record(
            worktree_id="wt-sparse-1",
            branch="worktree/wt-sparse-1",
            worktree_path=str(tmp_path / "wt"),
            repo="example",
            machine="box",
            platform_name="linux",
            tracking_path=tracking_dir,
            sparse_mode="no-cone",
            sparse_paths=["sub/a", "docs/a"],
        )
        loaded = tracking.load_record(tracking_dir / "wt-sparse-1.yaml")
        assert loaded.sparse_mode == "no-cone"
        assert loaded.sparse_paths == ["sub/a", "docs/a"]
        projected = main_mod._worktree_to_dict(rec)
        assert projected["sparse_mode"] == "no-cone"
        assert projected["sparse_paths"] == ["sub/a", "docs/a"]

    def test_non_sparse_record_omits_sparse_fields(self, tmp_path: Path) -> None:
        tracking_dir = tmp_path / "tracking"
        tracking_dir.mkdir()
        rec = tracking_lifecycle.create_new_record(
            worktree_id="wt-full-1",
            branch="worktree/wt-full-1",
            worktree_path=str(tmp_path / "wt"),
            repo="example",
            machine="box",
            platform_name="linux",
            tracking_path=tracking_dir,
        )
        raw_yaml = (tracking_dir / "wt-full-1.yaml").read_text(encoding="utf-8")
        assert "sparse_mode" not in raw_yaml
        assert "sparse_paths" not in raw_yaml
        projected = main_mod._worktree_to_dict(rec)
        assert "sparse_mode" not in projected
        assert "sparse_paths" not in projected

    def test_remote_create_rejects_sparse_flags_explicitly(self) -> None:
        args = argparse.Namespace(
            seed=None, bridge=False, system=False, caller_worktree=None,
            no_pair=False, sparse_paths=["sub/a"], sparse_mode="no-cone",
        )
        with pytest.raises(ValueError, match="remote create does not support --sparse-path/--sparse-mode"):
            create_destination._remote_options(args, None)
