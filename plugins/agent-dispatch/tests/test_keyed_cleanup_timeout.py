"""Keyed cleanup probes share the supervisor's remaining round budget."""

import json
import subprocess
from collections.abc import Sequence
from types import SimpleNamespace

import pytest

from agent_dispatch.core_v2 import worktree_adapter as adapter


def test_slow_windows_cleanup_can_verify_terminal_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter, "sys", SimpleNamespace(platform="win32"), raising=False)
    elapsed = 0.0

    def run(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        nonlocal elapsed
        if timeout < 17:
            raise subprocess.TimeoutExpired(argv, timeout)
        elapsed += 17
        if "--capabilities" in argv:
            payload = {"schema": "agent-worktrees.create-capabilities.v1", "reconcile_pending": True}
        else:
            assert "--reconcile-pending" in argv
            payload = {"creation": {"status": "terminal", "version": 1, "lifecycle_verified": True}}
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

    authority = adapter.WorktreesWorkspaceAuthority(
        launch_prefix=["worktrees"], runner=run, clock=lambda: elapsed,
    )
    assert authority.release_workspace_by_dedup_key(
        "key", task_id="task", repo="project", timeout_budget_s=35,
    )


@pytest.mark.parametrize(
    ("platform", "options", "expected"),
    [
        ("win32", {}, [60, 43, 26]),
        ("win32", {"timeout_s": 22}, [22, 22, 22]),
        ("win32", {"reconcile_timeout_s": 9}, [9, 9, 9]),
        ("linux", {}, [15, 15, 15]),
        ("darwin", {}, [15, 15, 15]),
    ],
)
def test_keyed_cleanup_probe_limits(
    monkeypatch: pytest.MonkeyPatch, platform: str, options: dict[str, float], expected: list[float],
) -> None:
    monkeypatch.setattr(adapter, "sys", SimpleNamespace(platform=platform))
    calls: list[float] = []

    def run(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(timeout)
        if "--capabilities" in argv:
            caps = {"schema": "agent-worktrees.create-capabilities.v1", "reconcile_pending": True}
            return subprocess.CompletedProcess(argv, 0, json.dumps(caps), "")
        assert "--reconcile-pending" in argv
        if "--origin" in argv:
            return subprocess.CompletedProcess(argv, 1, "{}", "")
        return subprocess.CompletedProcess(argv, 0, '{"creation":{"status":"terminal"}}', "")

    authority = adapter.WorktreesWorkspaceAuthority(
        launch_prefix=["worktrees"], runner=run, clock=lambda: len(calls) * 17.0,
        timeout_s=options.get("timeout_s", 60.0), reconcile_timeout_s=options.get("reconcile_timeout_s"),
    )
    assert not authority.release_workspace_by_dedup_key(
        "key", task_id="task", repo="project", timeout_budget_s=60,
    )
    assert calls == expected
