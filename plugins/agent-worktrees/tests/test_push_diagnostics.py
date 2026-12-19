"""Push-failure detail names the push-timeout override only for timeouts."""

from __future__ import annotations

import subprocess

from agent_worktrees import git_ops, push_diagnostics, push_timeout


def test_timed_out_push_detail_names_the_bound_override() -> None:
    message = push_timeout.message(
        subprocess.TimeoutExpired(["git", "push"], 180, output="rush: verifying"), 180,
    )
    pushed = git_ops.PushResult(ok=False, stderr=message, stdout="hook: prettier")
    assert pushed.failure_detail
    detail = push_diagnostics.push_failure_detail(pushed)
    assert "git (stdout): hook: prettier" in detail
    assert "git (stderr): git push timed out after 180s" in detail
    assert "rush: verifying" in detail
    assert "pr.push_timeout_seconds" in detail
    assert "repos.<name>.pr" in detail


def test_rejected_push_detail_omits_the_bound_override() -> None:
    detail = push_diagnostics.push_failure_detail(
        git_ops.PushResult(ok=False, stderr="! [rejected] pr/x -> pr/x (non-fast-forward)"),
    )
    assert "non-fast-forward" in detail
    assert "pr.push_timeout_seconds" not in detail
