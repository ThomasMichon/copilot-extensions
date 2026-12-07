"""Tests for the bridge-lock producer (#4272).

`bridge_lock.write` shells to `agent-worktrees session-lock` to mark a
bridge-owned Copilot session's liveness for the worktree picker. Best-effort:
no-op on missing args / missing binstub, never raise. The bridge never removes
the lock (it is session-keyed and provable-liveness; see the launch fence
tests).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from agent_bridge import bridge_lock


class _FakeProc:
    async def wait(self) -> int:
        return 0


# ── write: guards ──

@pytest.mark.asyncio
async def test_write_noops_without_required_fields() -> None:
    with patch.object(bridge_lock, "_agent_worktrees_bin") as m_bin:
        await bridge_lock.write("", "wt", 123)
        await bridge_lock.write("sid", None, 123)
        await bridge_lock.write("sid", "wt", None)
    m_bin.assert_not_called()  # bailed before resolving the binstub


@pytest.mark.asyncio
async def test_write_noops_when_no_binstub() -> None:
    with patch.object(bridge_lock, "_agent_worktrees_bin", return_value=None), \
         patch("asyncio.create_subprocess_exec") as m_exec:
        await bridge_lock.write("sid", "wt", 123)
    m_exec.assert_not_called()


@pytest.mark.asyncio
async def test_write_builds_correct_argv() -> None:
    with patch.object(bridge_lock, "_agent_worktrees_bin",
                      return_value="/bin/agent-worktrees"), \
         patch("asyncio.create_subprocess_exec",
               return_value=_FakeProc()) as m_exec:
        await bridge_lock.write("sid-a", "wt-a", 4321)
    argv = list(m_exec.call_args.args)
    assert argv == [
        "/bin/agent-worktrees", "session-lock", "write",
        "--session", "sid-a", "--worktree", "wt-a", "--pid", "4321",
    ]


@pytest.mark.asyncio
async def test_write_swallows_spawn_error() -> None:
    with patch.object(bridge_lock, "_agent_worktrees_bin",
                      return_value="/bin/agent-worktrees"), \
         patch("asyncio.create_subprocess_exec",
               side_effect=OSError("boom")):
        await bridge_lock.write("sid", "wt", 1)  # must not raise


def test_child_env_scrubs_venv_markers() -> None:
    with patch.dict("os.environ", {"VIRTUAL_ENV": "/x", "PYTHONPATH": "/y",
                                   "KEEP": "1"}, clear=False):
        env = bridge_lock._child_env()
    assert "VIRTUAL_ENV" not in env and "PYTHONPATH" not in env
    assert env.get("KEEP") == "1"
