"""Verify the exact Git command at the frozen checkout boundary."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import promote_release as promotion
import promotion_frozen_candidate as frozen
import pytest


@pytest.mark.parametrize("checkout", [False, True], ids=["import-only", "checkout"])
def test_frozen_checkout_uses_command_local_hook_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checkout: bool,
) -> None:
    dev_sha, main_before, candidate_sha = "a" * 40, "b" * 40, "c" * 40
    repo, directory = tmp_path / "repo", tmp_path / "frozen"
    destination = tmp_path / "nested" / ".." / "checkout"
    record = {"candidate_sha": candidate_sha}
    calls: list[tuple[list[str], Path]] = []

    def git(args: list[str], *, cwd: Path) -> str:
        calls.append((args, cwd))
        return ""

    argv = [
        "promotion_frozen_candidate.py", "--repo", str(repo), "--directory", str(directory),
        "--dev-sha", dev_sha, "--main-before", main_before, "--candidate-sha", candidate_sha,
    ]
    if checkout:
        argv.extend(["--checkout", str(destination)])
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(frozen, "import_candidate", lambda *_args, **_kwargs: record)
    monkeypatch.setattr(promotion, "_git", git)

    frozen.main()

    expected = [
        (["-c", f"core.hooksPath={os.devnull}", "worktree", "add", "--detach",
          str(destination.resolve()), candidate_sha], repo),
    ] if checkout else []
    assert calls == expected
