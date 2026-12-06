"""Tests for the bridge-lock producer (#4272).

`bridge_lock.write` shells to `agent-worktrees session-lock` to mark a
bridge-owned Copilot session's liveness for the worktree picker, and
`remove_owned` clears it only for the captured launch. Best-effort: no-op on
missing args / missing binstub, never raise.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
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


# ── remove_owned: bound to the captured launch, never the session alone ──

def _write_lock(path: Path, **fields: Any) -> None:
    import json

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fields), encoding="utf-8")


@pytest.mark.parametrize(
    ("fields", "removed"),
    [
        ({"session_id": "sid", "pid": 41, "start_time": "birth-41"}, True),
        # A replacement launch of the same session rewrote the lock.
        ({"session_id": "sid", "pid": 42, "start_time": "birth-42"}, False),
        # Same pid reused by a different process.
        ({"session_id": "sid", "pid": 41, "start_time": "birth-other"}, False),
        ({"session_id": "other", "pid": 41, "start_time": "birth-41"}, False),
    ],
)
def test_remove_owned_clears_only_the_captured_launchs_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any], removed: bool,
) -> None:
    path = tmp_path / "sid" / "bridge.lock"
    monkeypatch.setattr(bridge_lock, "_lock_path", lambda _sid: path)
    _write_lock(path, **fields)

    assert bridge_lock.remove_owned("sid", 41, "birth-41") is removed
    assert path.exists() is not removed


def test_remove_owned_never_raises_and_needs_a_pinned_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "sid" / "bridge.lock"
    monkeypatch.setattr(bridge_lock, "_lock_path", lambda _sid: path)
    assert bridge_lock.remove_owned("sid", 41, "birth-41") is False  # no lock
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    assert bridge_lock.remove_owned("sid", 41, "birth-41") is False
    _write_lock(path, session_id="sid", pid=41, start_time="birth-41")
    assert bridge_lock.remove_owned("sid", None) is False
    assert bridge_lock.remove_owned("", 41) is False
    assert path.exists()


def test_child_env_scrubs_venv_markers() -> None:
    with patch.dict("os.environ", {"VIRTUAL_ENV": "/x", "PYTHONPATH": "/y",
                                   "KEEP": "1"}, clear=False):
        env = bridge_lock._child_env()
    assert "VIRTUAL_ENV" not in env and "PYTHONPATH" not in env
    assert env.get("KEEP") == "1"
