"""Regression tests for the process-group teardown guard (#1001).

Tearing down a spawned agent signals the child's process group. That is only
safe when the child leads its own group. If a spawn path forgets
``start_new_session`` the child inherits the bridge's process group, and a naive
``os.killpg(os.getpgid(pid), ...)`` would signal the **bridge itself** -- which
is exactly how stopping a remote/SSH session took the whole daemon down. These
tests pin ``safe_killpg``'s refusal to ever signal our own group.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from typing import NoReturn

import pytest

from agent_bridge.procgroup import kill_pinned_group, safe_killpg

if sys.platform == "win32":
    pytest.skip(
        "POSIX process group APIs are not available on this platform",
        allow_module_level=True,
    )


def test_safe_killpg_refuses_own_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """If the child shares our process group, no group signal is sent."""
    own_pgid = os.getpgid(0)
    killed: list[tuple[int, int]] = []

    # Pretend the child's pgid resolves to OUR process group.
    monkeypatch.setattr(os, "getpgid", lambda pid: own_pgid)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))

    sent = safe_killpg(1234, signal.SIGTERM)

    assert sent is False
    assert killed == []  # never signaled our own group


def test_safe_killpg_signals_foreign_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """A child in its own group is signaled normally."""
    own_pgid = os.getpgid(0)
    child_pgid = own_pgid + 4321  # any group that is not ours
    killed: list[tuple[int, int]] = []

    # getpgid(0) must still report OUR group; the child resolves elsewhere.
    monkeypatch.setattr(
        os, "getpgid", lambda pid: own_pgid if pid == 0 else child_pgid
    )
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))

    sent = safe_killpg(1234, signal.SIGTERM)

    assert sent is True
    assert killed == [(child_pgid, signal.SIGTERM)]


def test_safe_killpg_handles_dead_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    """A vanished pid is reported as not-signaled rather than raising."""
    def _boom(pid: int) -> NoReturn:
        raise ProcessLookupError

    monkeypatch.setattr(os, "getpgid", _boom)
    monkeypatch.setattr(
        os, "killpg",
        lambda *a: (_ for _ in ()).throw(AssertionError("must not be called")),
    )

    assert safe_killpg(4242, signal.SIGTERM) is False


@pytest.mark.parametrize(
    ("pgid", "token", "signalled"),
    [
        (4242, "tok", True), (4242, "another-process", False),
        (1, "tok", False), (None, "tok", False),
    ],
    ids=["pinned-leader", "reused-pid", "init", "own-group"],
)
def test_kill_pinned_group_signals_only_the_group_its_pinned_leader_leads(
    monkeypatch: pytest.MonkeyPatch, pgid: int | None, token: str, signalled: bool,
) -> None:
    """4845486989: a group is force-killed only while its leader proves it."""
    pgid = os.getpgrp() if pgid is None else pgid
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "killpg", lambda group, sig: killed.append((group, sig)))
    monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda _pid: "tok")

    assert kill_pinned_group(pgid, token) is True

    if signalled:
        assert killed[-1] == (pgid, signal.SIGKILL)
        assert {group for group, _sig in killed} == {pgid}
    else:
        assert killed == []


# A tool or MCP server the Host's child starts in a session of its own (as
# agent-mcp's tree reaper spawns them) leaves the Host's group.
_TREE = r"""
import subprocess, sys, time
mode = sys.argv[1]
if mode == "leader":
    kid = subprocess.Popen([sys.executable, "-c", sys.argv[2], "child", sys.argv[2]])
    time.sleep(3600)
elif mode == "child":
    sub = subprocess.Popen(
        [sys.executable, "-c", sys.argv[2], "escapee", sys.argv[2]], start_new_session=True,
    )
    time.sleep(3600)
else:
    time.sleep(3600)
"""


def _stat(pid: int) -> list[str] | None:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            raw = fh.read()
    except OSError:
        return None
    return raw[raw.rfind(")") + 2:].split()


def _children(pid: int) -> list[int]:
    kids: list[int] = []
    for entry in os.listdir("/proc"):
        fields = _stat(int(entry)) if entry.isdigit() else None
        if fields is not None and int(fields[1]) == pid:
            kids.append(int(entry))
    return kids


def _state(pid: int) -> str | None:
    fields = _stat(pid)
    return None if fields is None else fields[0]


_Pin = tuple[int, str]


@pytest.fixture
def escaped_tree(
    real_process_table: None,
) -> Iterator[tuple[list[_Pin], subprocess.Popen[bytes]]]:
    """A leader, its child in its group, and a grandchild in a session of its own."""
    import time

    from zdd.diagnostics import process_start_time

    if not sys.platform.startswith("linux"):
        pytest.skip("spawns and inspects a real process tree through /proc")
    kill = os.kill  # the test may patch it
    leader = subprocess.Popen(
        [sys.executable, "-c", _TREE, "leader", _TREE], start_new_session=True,
    )
    pids: list[int] = [leader.pid]
    tokens: list[str | None] = [process_start_time(leader.pid)]
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and len(pids) < 3:
            kids = _children(pids[-1])
            if kids:
                pids.append(kids[0])
                tokens.append(process_start_time(kids[0]))
            else:
                time.sleep(0.05)
        assert len(pids) == 3, "the tree did not start"
        assert all(tokens)
        assert os.getpgid(pids[2]) != leader.pid
        yield [(pid, token) for pid, token in zip(pids, tokens) if token], leader
    finally:
        for pid, token in reversed(list(zip(pids, tokens))):
            if process_start_time(pid) == token:
                try:
                    kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        leader.kill()
        leader.wait(timeout=5)


def _gone(pid: int, token: str) -> bool:
    from zdd.diagnostics import process_start_time

    return _state(pid) in (None, "Z", "X") or process_start_time(pid) != token


def test_kill_pinned_kills_a_descendant_that_left_the_group(
    escaped_tree: tuple[list[_Pin], subprocess.Popen[bytes]],
) -> None:
    """4846499455: a descendant outside the group is killed and seen gone before success."""
    from agent_bridge.session_host_launch_fence import _kill_pinned

    (leader, child, escapee), proc = escaped_tree

    assert _kill_pinned([child, leader], leader) is True

    proc.wait(timeout=5)
    assert _gone(*escapee)
    assert _gone(*child)


def test_kill_pinned_fails_closed_and_kills_nothing_when_a_descendant_survives(
    escaped_tree: tuple[list[_Pin], subprocess.Popen[bytes]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4846499455: a surviving escapee leaves the whole tree alive and running, for a retry."""
    from agent_bridge.session_host_launch_fence import _kill_pinned

    (leader, child, escapee), _proc = escaped_tree
    real_kill = os.kill

    def refuse(pid: int, sig: int) -> None:
        if pid == escapee[0] and sig == signal.SIGKILL:
            raise PermissionError(1, "refused")
        real_kill(pid, sig)

    monkeypatch.setattr(os, "kill", refuse)

    assert _kill_pinned([child, leader], leader) is False

    import time

    for pid, token in (leader, child, escapee):
        assert not _gone(pid, token)
        deadline = time.monotonic() + 2
        while _state(pid) in ("T", "t") and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _state(pid) not in ("T", "t")
