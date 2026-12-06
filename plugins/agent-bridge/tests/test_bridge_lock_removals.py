"""Launch-bound bridge-lock cleanup ordering (#4272).

``bridge_lock.remove_sync`` is fire-and-forget, so a delayed removal could
otherwise delete the lock a replacement launch for the same session has just
written. Each removal child is tracked until it exits, and a later ``write``
for that session first waits for it (killing it after ``_TIMEOUT_S``).
"""

from __future__ import annotations

import asyncio
import subprocess

import pytest

from agent_bridge import bridge_lock


class _WriteProc:
    async def wait(self) -> int:
        return 0


class _Removal:
    """A tracked ``session-lock remove`` child, as ``subprocess.Popen`` exposes it."""

    def __init__(self, events: list[str], name: str, *, hangs: bool = False) -> None:
        self.events, self.name, self.hangs = events, name, hangs
        self.done = False

    def poll(self) -> int | None:
        return 0 if self.done else None

    def wait(self, timeout: float | None = None) -> int:
        if self.hangs and not self.done:
            self.events.append(f"{self.name}:timed-out")
            raise subprocess.TimeoutExpired("agent-worktrees", timeout or 0.0)
        self.done = True
        self.events.append(f"{self.name}:exited")
        return 0

    def kill(self) -> None:
        self.done = True
        self.events.append(f"{self.name}:killed")


@pytest.fixture(autouse=True)
def _no_pending_removals(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_lock, "_pending_removals", {})


def _spawn_removals(
    monkeypatch: pytest.MonkeyPatch, events: list[str], removals: dict[str, _Removal],
) -> None:
    monkeypatch.setattr(bridge_lock, "_agent_worktrees_bin", lambda: "/bin/agent-worktrees")

    def popen(argv: list[str], **_kwargs: object) -> _Removal:
        return removals[argv[argv.index("--session") + 1]]

    async def exec_write(*argv: str, **_kwargs: object) -> _WriteProc:
        events.append(f"write:{argv[argv.index('--session') + 1]}")
        return _WriteProc()

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", exec_write)


@pytest.mark.asyncio
@pytest.mark.parametrize("hangs", [False, True])
async def test_a_write_waits_for_its_own_sessions_pending_removal(
    monkeypatch: pytest.MonkeyPatch, hangs: bool,
) -> None:
    events: list[str] = []
    removals = {
        "sid-a": _Removal(events, "remove-a", hangs=hangs), "sid-b": _Removal(events, "remove-b"),
    }
    _spawn_removals(monkeypatch, events, removals)
    bridge_lock.remove_sync("sid-a")
    bridge_lock.remove_sync("sid-b")

    await bridge_lock.write("sid-a", "wt", 4321)

    killed = ["remove-a:timed-out", "remove-a:killed"] if hangs else []
    assert events == [*killed, "remove-a:exited", "write:sid-a"]
    # Another session's removal neither delays this write nor leaves tracking.
    assert list(bridge_lock._pending_removals) == ["sid-b"]
    await bridge_lock.write("sid-b", "wt", 4322)
    assert events[-2:] == ["remove-b:exited", "write:sid-b"]
    assert bridge_lock._pending_removals == {}


def test_a_finished_removal_is_reaped_by_the_next_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    removals = {"sid-a": _Removal(events, "remove-a"), "sid-b": _Removal(events, "remove-b")}
    _spawn_removals(monkeypatch, events, removals)
    bridge_lock.remove_sync("sid-a")
    removals["sid-a"].done = True

    bridge_lock.remove_sync("sid-b")

    tracked = {sid: [id(proc) for proc in procs] for sid, procs in bridge_lock._pending_removals.items()}
    assert tracked == {"sid-b": [id(removals["sid-b"])]}
