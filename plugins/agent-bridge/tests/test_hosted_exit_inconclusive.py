"""Hosted cleanup clears a process only on positive evidence that it exited.

A process whose state or identity this frontend cannot read (an unreadable
``/proc`` entry, a denied handle) may still be the survivor of a hosted
launch. It stays pending and blocks a relaunch; only a confirmed exit, or a
start-time identity that positively differs from the recorded one, clears it.
"""

from __future__ import annotations

import builtins
import contextlib
import subprocess
import sys
import time
from collections.abc import Iterator
from typing import Any

import pytest

from agent_bridge import hosted_cleanup_pending, hosted_transport_launch
from agent_bridge.hosted_cleanup_pending import HostedCleanupPendingError

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")


@pytest.fixture
def sleeper() -> Iterator[subprocess.Popen[bytes]]:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        yield proc
    finally:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(5)


@pytest.fixture
def unreadable(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Make the listed pids' identity and state evidence unreadable."""
    hidden: list[int] = []
    real_open = builtins.open

    def guarded_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if any(str(file) == f"/proc/{pid}/stat" for pid in hidden):
            raise PermissionError("denied")
        return real_open(file, *args, **kwargs)

    def no_observation(_pid: int, _start: str) -> bool:
        raise ProcessLookupError("live process reference has unavailable birth evidence")

    def no_start_time(pid: int) -> str | None:
        return None if pid in hidden else real_start_time(pid)

    from zdd import diagnostics

    real_start_time = diagnostics.process_start_time
    monkeypatch.setattr(hosted_transport_launch, "open", guarded_open, raising=False)
    monkeypatch.setattr("zdd.process_exit.observe_original_exit", no_observation)
    monkeypatch.setattr(diagnostics, "process_start_time", no_start_time)
    return hidden


@linux_only
def test_unreadable_state_of_a_live_process_is_not_an_exit(
    sleeper: subprocess.Popen[bytes], unreadable: list[int],
) -> None:
    assert hosted_transport_launch.exit_evidence(sleeper.pid) is False
    unreadable.append(sleeper.pid)

    assert hosted_transport_launch.exit_evidence(sleeper.pid) is None
    assert not hosted_transport_launch._process_gone(sleeper.pid)
    assert not hosted_cleanup_pending.exited(sleeper.pid, "12345")
    assert not hosted_cleanup_pending.exited(sleeper.pid, None)
    assert not hosted_transport_launch.wait_gone([sleeper.pid], 0.1, {sleeper.pid: "12345"})


@linux_only
def test_a_survivor_with_unreadable_evidence_stays_pending_until_it_exits(
    sleeper: subprocess.Popen[bytes], unreadable: list[int],
) -> None:
    from zdd.diagnostics import process_start_time

    start = process_start_time(sleeper.pid)
    unreadable.append(sleeper.pid)

    assert hosted_cleanup_pending.record("sid-hidden", [sleeper.pid], {sleeper.pid: start})
    assert not hosted_cleanup_pending.settled("sid-hidden", 0.1)
    with pytest.raises(HostedCleanupPendingError):
        hosted_cleanup_pending.require_settled("sid-hidden")
    assert hosted_cleanup_pending._path("sid-hidden").exists()

    sleeper.kill()
    sleeper.wait(5)
    # A pid the kernel no longer knows is a confirmed exit, readable or not.
    assert hosted_transport_launch.exit_evidence(sleeper.pid) is True
    hosted_cleanup_pending.require_settled("sid-hidden")
    assert not hosted_cleanup_pending._path("sid-hidden").exists()


def test_a_positively_different_identity_clears_the_entry(
    sleeper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_observation(_pid: int, _start: str) -> bool:
        raise ProcessLookupError("unavailable")

    monkeypatch.setattr("zdd.process_exit.observe_original_exit", no_observation)
    # The pid is alive but carries another identity: it was reused.
    assert hosted_cleanup_pending.exited(sleeper.pid, "1")
    assert hosted_transport_launch.wait_gone([sleeper.pid], 0.1, {sleeper.pid: "1"})
    assert not hosted_transport_launch.wait_gone([sleeper.pid], 0.1)


@linux_only
def test_a_zombie_is_a_confirmed_exit() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        for _ in range(200):
            if hosted_transport_launch.exit_evidence(proc.pid) is True:
                break
            time.sleep(0.02)
        assert hosted_transport_launch.exit_evidence(proc.pid) is True
    finally:
        proc.wait(5)


def test_terminating_a_tree_with_unreadable_evidence_still_binds_identity(
    sleeper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hosted_transport_launch, "exit_evidence", lambda _pid: None)
    seen: list[tuple[int, str | None]] = []

    def refuse(pid: int, expected: str | None) -> str:
        seen.append((pid, expected))
        return "identity-unavailable"

    monkeypatch.setattr(hosted_transport_launch, "terminate_retained", refuse)
    retired = hosted_transport_launch.terminate_hosted_tree(sleeper.pid, None, None, None)
    signalled, denied, refused = retired.signalled, retired.denied, retired.refused
    # Unknown state is a candidate, not skipped as exited; the identity-bound
    # primitive then decides, and what it refuses stays held.
    assert seen == [(sleeper.pid, None)]
    assert (signalled, denied, refused) == ([], [], [sleeper.pid])
