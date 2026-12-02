"""Push-failure detail names the push-timeout override only for timeouts."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

from agent_worktrees import push_diagnostics, push_timeout


def test_timed_out_push_detail_names_the_bound_override() -> None:
    stderr = push_timeout.message(subprocess.TimeoutExpired(["git", "push"], 180), 180)
    detail = push_diagnostics.push_failure_detail(SimpleNamespace(stdout="", stderr=stderr))
    assert "timed out after 180s" in detail
    assert "pr.push_timeout_seconds" in detail
    assert "repos.<name>.pr" in detail


def test_rejected_push_detail_omits_the_bound_override() -> None:
    detail = push_diagnostics.push_failure_detail(
        SimpleNamespace(stdout="", stderr="! [rejected] pr/x -> pr/x (non-fast-forward)"),
    )
    assert "non-fast-forward" in detail
    assert "pr.push_timeout_seconds" not in detail
