"""A hosted reap identifies each process in the same read that enumerated it.

Retiring a hosted transport signals its child's tree. Each descendant's start
token must come from the ``/proc`` read that made it a member, and custody must
hold exactly those tokens: a pid reused after the census belongs to another
process and is never signalled or adopted.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from zdd.diagnostics import process_start_time

from agent_bridge import hosted_cleanup_pending
from agent_bridge import hosted_process_census as census
from agent_bridge import hosted_transport_launch as htl

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")


def _stat(pid: int, comm: str, ppid: int, pgrp: int, start: str) -> str:
    rest = ["S", str(ppid), str(pgrp), *["0"] * 16, start, "0"]
    return f"{pid} ({comm}) " + " ".join(rest)


@pytest.mark.parametrize("comm", ["sleep", "a b", "x) (y", ")"])
def test_stat_fields_are_counted_after_the_last_parenthesis(comm: str) -> None:
    assert census.parse_stat(_stat(7, comm, 3, 5, "424242")) == census.CensusEntry(3, 5, "424242")


@pytest.mark.parametrize(
    "raw", ["", "7 sleep S 1 2", "7 (sleep) S 1 2 3", _stat(7, "s", 1, 2, "x")],
)
def test_malformed_stat_is_not_a_member(raw: str) -> None:
    assert census.parse_stat(raw) is None


def test_descendants_are_transitive_shallow_first_with_their_own_tokens() -> None:
    processes = {
        10: census.CensusEntry(1, 10, "t10"),
        12: census.CensusEntry(10, 10, "t12"),
        11: census.CensusEntry(10, 10, "t11"),
        20: census.CensusEntry(11, 20, "t20"),
        30: census.CensusEntry(1, 30, "t30"),
    }

    assert census.descendants(10, processes) == [(11, "t11"), (12, "t12"), (20, "t20")]


@pytest.fixture
def sleepers() -> Iterator[list[subprocess.Popen[bytes]]]:
    procs: list[subprocess.Popen[bytes]] = []
    yield procs
    for proc in procs:
        proc.kill()
        proc.wait(5)


@linux_only
def test_snapshot_reads_the_token_the_identity_primitive_reads(
    sleepers: list[subprocess.Popen[bytes]],
) -> None:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    sleepers.append(proc)

    entry = census.snapshot()[proc.pid]

    assert entry.start == process_start_time(proc.pid)
    assert entry.ppid == os.getpid()


def test_a_pid_reused_after_the_census_is_refused_not_signalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The census saw 1003 as the child's descendant with token "A"; by the
    # time its signal is due an unrelated process holds pid 1003 ("B").
    monkeypatch.setattr(census, "snapshot", lambda: {
        1001: census.CensusEntry(1, 1001, "host"),
        1002: census.CensusEntry(1001, 1001, "child"),
        1003: census.CensusEntry(1002, 1001, "A"),
    })
    current = {1001: "host", 1002: "child", 1003: "B"}
    # A token read now would describe the new owner of 1003.
    monkeypatch.setattr("zdd.diagnostics.process_start_time", current.get)
    monkeypatch.setattr(htl, "_process_gone", lambda _pid: False)
    monkeypatch.setattr(htl, "_signal_denied", lambda _pid: False)
    signalled: list[int] = []

    def terminate(pid: int, expected: str | None) -> str:
        if current[pid] != expected:
            return "pidfd-identity-mismatch"
        signalled.append(pid)
        return "pidfd"

    monkeypatch.setattr(htl, "terminate_retained", terminate)

    retired = htl.terminate_hosted_tree(1002, "child", 1001, "host")

    assert retired.refused == [1003] and 1003 not in signalled
    assert sorted(signalled) == [1001, 1002]
    assert retired.starts == {1002: "child", 1003: "A", 1001: "host"}


def test_a_root_that_is_no_longer_the_child_is_refused_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(census, "snapshot", lambda: {
        1002: census.CensusEntry(1, 1002, "reused"),
        1003: census.CensusEntry(1002, 1002, "theirs"),
    })

    assert htl._tree_census(1002, "child") == [(1002, "child", False)]


def test_custody_holds_the_census_tokens_never_a_later_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(htl, "terminate_hosted_tree", lambda *_args: htl.HostedRetirement(
        [1001, 1002, 1003], [], [], {1001: "host", 1002: "child", 1003: "A"},
    ))
    monkeypatch.setattr("agent_remote_driver.session_host.osutil.reap_zombie", lambda _pid: None)
    held: dict[str, Any] = {}

    def record(
        session_id: str, pids: list[int], starts: dict[int, str | None], **_kwargs: Any,
    ) -> bool:
        held.update(session_id=session_id, pids=list(pids), starts=dict(starts))
        return True

    monkeypatch.setattr(hosted_cleanup_pending, "record", record)
    rec = type("Rec", (), {
        "session_id": "s1", "host_pid": 1001, "child_pid": 1002,
        "extra": {"child_process_start": "child", "host_process_start": "host"},
    })()

    htl.retire_hosted_record(rec)

    assert held["pids"] == [1001, 1002, 1003]
    assert held["starts"] == {1001: "host", 1002: "child", 1003: "A"}


@linux_only
def test_a_pid_recorded_without_identity_is_held_until_it_is_gone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sleepers: list[subprocess.Popen[bytes]],
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    sleepers.append(proc)

    assert hosted_cleanup_pending.record("s1", [proc.pid], {})
    assert not hosted_cleanup_pending.settled("s1")

    proc.kill()
    proc.wait(5)
    assert hosted_cleanup_pending.settled("s1")
