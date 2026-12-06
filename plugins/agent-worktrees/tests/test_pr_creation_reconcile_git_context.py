"""Concurrent management requests must not share PR-push permission."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import threading

import pytest

from agent_worktrees import git_ops, hooks

pytestmark = pytest.mark.contract("agent_worktrees.pr_publish.publication_state")


def _permission(root: Path) -> str:
    return git_ops.git(
        "-c", "alias.read-pr-context=!printf '%s\\n' \"${AGENT_WORKTREES_PR_PUSH-unset}\"",
        "read-pr-context", cwd=root, timeout=5, kill_tree=True,
    ).stdout.strip()


def test_authorized_request_does_not_authorize_another_threads_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_PR_PUSH", raising=False)
    git_ops.git("init", "--quiet", cwd=tmp_path, timeout=5, kill_tree=True)
    entered, release = threading.Event(), threading.Event()

    def authorized() -> str:
        with hooks.allow_pr_push():
            entered.set()
            assert release.wait(15)
            return _permission(tmp_path)

    with ThreadPoolExecutor(max_workers=1) as callers:
        future = callers.submit(authorized)
        try:
            assert entered.wait(5)
            unscoped = _permission(tmp_path)
        finally:
            release.set()
        scoped = future.result(timeout=10)
    assert unscoped == "unset"
    assert scoped == "1"
    assert "AGENT_WORKTREES_PR_PUSH" not in os.environ


def test_overlapping_authorized_requests_can_finish_out_of_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_WORKTREES_PR_PUSH", "prior")
    git_ops.git("init", "--quiet", cwd=tmp_path, timeout=5, kill_tree=True)
    first_entered, first_release = threading.Event(), threading.Event()
    second_entered, second_release = threading.Event(), threading.Event()

    def first() -> None:
        with hooks.allow_pr_push():
            first_entered.set()
            assert first_release.wait(15)

    def second() -> str:
        with hooks.allow_pr_push():
            second_entered.set()
            assert second_release.wait(15)
            return _permission(tmp_path)

    with ThreadPoolExecutor(max_workers=2) as callers:
        before = callers.submit(first)
        try:
            assert first_entered.wait(5)
            after = callers.submit(second)
            assert second_entered.wait(5)
            first_release.set()
            before.result(timeout=5)
        finally:
            first_release.set()
            second_release.set()
        assert after.result(timeout=10) == "1"
    assert os.environ["AGENT_WORKTREES_PR_PUSH"] == "prior"
