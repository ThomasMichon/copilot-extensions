"""The hosted-launch custody model, case by case.

A hosted SSH/command launch is stopped only through its Session Host: the
bridge may send one SIGTERM, to the Host, bound to the start token pinned when
the Host was created. It never signals the child, a descendant or a process
group, and never re-derives an identity from a pid later. Every member's
outcome is gone (confirmed), awaiting (its Host was signalled) or pending;
only a launch whose every member is confirmed gone releases its durable hold
or retires its Host index record.

Each row below drives :func:`retire_launch` (and, for the record-level rows,
:class:`HostedLaunchCustody`) with fake process evidence and asserts the two
invariants: nothing unpinned is signalled, and nothing is retired without
confirmation.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_bridge import hosted_cleanup_pending, hosted_transport_launch
from agent_bridge.hosted_transport_launch import HostedLaunchCustody, retire_launch, same_launch
from agent_bridge.session_host.host_index import HostRecord
from agent_bridge.session_host.local_spawner import LocalSpawner
from agent_bridge.session_host.pinned_host import PinnedSpawnedHost

_HOST, _CHILD = 41001, 41002
_HOST_START, _CHILD_START = "host-born", "child-born"


@dataclass
class _World:
    """Fake process evidence and a record of every signal attempt."""

    signal_method: str = "pidfd"
    signal_killed: bool = True
    # Whether each member exits once the Host is signalled (or already has).
    host_exits: bool = True
    child_exits: bool = True
    host_gone_before: bool = False
    readable: bool = True
    current_host_token: str | None = _HOST_START
    gated: list[tuple[int, str]] = field(default_factory=list)
    raw_kills: list[tuple[int, int]] = field(default_factory=list)
    stopped: bool = False

    def exited(self, pid: int, start: str | None) -> bool:
        if not self.readable:
            return False
        if pid == _HOST:
            return self.host_gone_before or (self.stopped and self.host_exits)
        if pid == _CHILD:
            return (self.host_gone_before or self.stopped) and self.child_exits
        raise AssertionError(f"evidence read for an unknown pid {pid}")

    def terminate(self, pid: int, expected: str) -> dict[str, Any]:
        self.gated.append((pid, expected))
        killed = self.signal_method in {"pidfd", "windows-verified-handle"} and self.signal_killed
        if killed and pid == _HOST:
            self.stopped = True
        return {"method": self.signal_method, "killed": killed}

    def kill(self, pid: int, signum: int) -> None:
        self.raw_kills.append((pid, signum))
        if pid == _HOST and signum == signal.SIGTERM:
            self.stopped = True


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    import zdd.diagnostics

    w = _World()
    monkeypatch.setattr(hosted_cleanup_pending, "exited", w.exited)
    monkeypatch.setattr(hosted_cleanup_pending, "group_gone", lambda pgid, start: w.exited(_HOST, start))
    monkeypatch.setattr(zdd.diagnostics, "terminate_pid_if_identity", w.terminate)
    monkeypatch.setattr(zdd.diagnostics, "process_start_time", lambda pid: w.current_host_token)
    monkeypatch.setattr(os, "kill", w.kill)
    monkeypatch.setattr(
        "agent_remote_driver.session_host.osutil.reap_zombie", lambda pid, *, attempts=1: None,
    )
    monkeypatch.setattr(hosted_transport_launch, "_REAP_GRACE_S", 0.1)
    monkeypatch.setattr(hosted_transport_launch, "ELEVATED_EXIT_GRACE_S", 0.1)
    return w


# name, world settings, host token, expected Host outcome, launch gone
_ROWS: list[tuple[str, dict[str, Any], str | None, str, bool]] = [
    ("pinned Host stops its tree", {}, _HOST_START, "signalled", True),
    ("pid reused before creation was pinned", {}, None, "refused", False),
    ("pid reused after creation (readiness or later)",
     {"signal_method": "pidfd-identity-mismatch"}, _HOST_START, "refused", False),
    ("handle could not be opened", {"signal_method": "pidfd-open-failed"}, _HOST_START, "failed", False),
    ("signal failed", {"signal_method": "pidfd-signal-failed"}, _HOST_START, "failed", False),
    ("signal denied (Windows handle)",
     {"signal_method": "windows-handle-unavailable"}, _HOST_START, "failed", False),
    ("verified handle but no signal delivered", {"signal_killed": False}, _HOST_START, "failed", False),
    ("no pidfd: token still pinned", {"signal_method": "pidfd-unavailable"}, _HOST_START, "signalled", True),
    ("no pidfd: pid reused", {"signal_method": "pidfd-unavailable", "current_host_token": "other"},
     _HOST_START, "refused", False),
    ("Host gone, child survives", {"host_gone_before": True, "child_exits": False},
     _HOST_START, "gone", False),
    ("Host ignores its stop", {"host_exits": False, "child_exits": False}, _HOST_START, "signalled", False),
    ("exit evidence unreadable", {"readable": False}, _HOST_START, "signalled", False),
]


@pytest.mark.parametrize(
    ("settings", "host_start", "outcome", "gone"),
    [row[1:] for row in _ROWS], ids=[row[0] for row in _ROWS],
)
def test_only_the_pinned_host_is_signalled_and_only_confirmed_exits_release(
    world: _World, settings: dict[str, Any], host_start: str | None, outcome: str, gone: bool,
) -> None:
    for name, value in settings.items():
        setattr(world, name, value)

    retired = retire_launch(
        "sid-matrix", "launch-1", host=(_HOST, host_start), child=(_CHILD, _CHILD_START),
    )

    # Nothing but the creation-pinned Host is ever a signal target.
    assert all(pid == _HOST and start == host_start and start for pid, start in world.gated)
    assert all(pid == _HOST for pid, _ in world.raw_kills)
    if world.raw_kills:
        assert world.signal_method == "pidfd-unavailable" and world.current_host_token == host_start
    reported = {"signalled": retired.signalled, "failed": retired.failed, "refused": retired.refused}
    assert reported == {name: [_HOST] if name == outcome else [] for name in reported}
    assert retired.gone is gone
    assert retired.held_durably
    entry = hosted_cleanup_pending._path("sid-matrix", "launch-1")
    if gone:
        assert retired.held == [] and not entry.exists()
    else:
        assert retired.held and entry.exists()
        with pytest.raises(hosted_cleanup_pending.HostedCleanupPendingError):
            hosted_cleanup_pending.require_settled("sid-matrix")


def test_a_signalled_host_not_yet_seen_to_exit_is_awaiting(world: _World) -> None:
    world.host_exits = world.child_exits = False

    retired = retire_launch("sid-a", "n", host=(_HOST, _HOST_START), child=(_CHILD, _CHILD_START))

    assert retired.members == {"host": "awaiting", "child": "awaiting"}
    assert sorted(retired.held) == [_HOST, _CHILD]


def test_a_failed_hold_leaves_the_index_record_as_the_obligation(
    world: _World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_write(path: Any, entry: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(hosted_cleanup_pending, "_write", no_write)
    world.host_exits = world.child_exits = False

    retired = retire_launch("sid-w", "n", host=(_HOST, _HOST_START), child=(_CHILD, _CHILD_START))

    assert not retired.held_durably and not retired.gone


def test_a_busy_ledger_is_never_settled(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from single_instance_lease import AlreadyRunningError

    def busy(self: Any) -> None:
        raise AlreadyRunningError(Path("held-elsewhere.lock"), 4242)

    monkeypatch.setattr("single_instance_lease.SingleInstance.acquire", busy)
    monkeypatch.setattr(hosted_cleanup_pending, "_LEASE_TIMEOUT_S", 0.05)

    retired = retire_launch("sid-b", "n", host=(_HOST, _HOST_START), child=(_CHILD, _CHILD_START))

    assert not retired.held_durably
    assert hosted_cleanup_pending.settled("sid-b", grace=0) is False


def test_an_unreadable_ledger_entry_refuses_every_relaunch(world: _World) -> None:
    path = hosted_cleanup_pending._path("sid-u", "n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{garbage", encoding="utf-8")

    retired = retire_launch("sid-u", "n", host=(_HOST, _HOST_START), child=(_CHILD, _CHILD_START))

    assert not retired.held_durably
    assert path.read_text(encoding="utf-8") == "{garbage"
    with pytest.raises(hosted_cleanup_pending.HostedCleanupPendingError):
        hosted_cleanup_pending.require_settled("sid-u")


def test_an_unlistable_ledger_directory_refuses_every_relaunch(
    world: _World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.host_exits = world.child_exits = False
    retired = retire_launch("sid-l", "n", host=(_HOST, _HOST_START), child=(_CHILD, _CHILD_START))
    assert retired.held_durably

    def denied(path: Any) -> Any:
        raise PermissionError(13, "listing denied", str(path))

    # Creating the lease still works; only the listing is refused.
    monkeypatch.setattr(os, "scandir", denied)

    assert hosted_cleanup_pending.settled("sid-l", grace=0) is False
    with pytest.raises(hosted_cleanup_pending.HostedCleanupPendingError):
        hosted_cleanup_pending.require_settled("sid-l")


# -- record level: the index is retired only for a confirmed, matching launch --


class _Index:
    def __init__(
        self, record: Any, *, readable: bool = True, world: _World | None = None,
        markable: bool = True,
    ) -> None:
        self.record, self.readable, self.world, self.markable = record, readable, world, markable
        self.calls: list[bool] = []
        self.threads: list[threading.Thread] = []
        # Each committed marker, with the Host signals sent before it.
        self.marks: list[tuple[Any, int]] = []

    def admit(self, session_id: str) -> Any:
        from agent_bridge.session_host.host_index import HostIndexFenceError

        self.threads.append(threading.current_thread())
        if not self.readable:
            raise HostIndexFenceError("read")
        return self.record

    def fenced_launch(
        self, session_id: str, expected: Any, *, replacement: Any = None, **_kw: Any,
    ) -> None:
        from agent_bridge.session_host.host_index import HostIndexFenceError

        self.threads.append(threading.current_thread())
        if not self.readable:
            raise HostIndexFenceError("read")
        if expected is not self.record:
            raise HostIndexFenceError("superseded")
        if not self.markable:
            raise HostIndexFenceError("lock")
        self.marks.append((replacement, len(self.world.gated) if self.world else 0))
        self.record = replacement

    def retire_matching(
        self, session_id: str, matches: Any, *, confirmed_stop: bool = False,
    ) -> bool | None:
        assert confirmed_stop  # only a verified stop retires the record
        self.threads.append(threading.current_thread())
        if not self.readable:
            from agent_bridge.session_host.host_inventory import HostInventoryError

            raise HostInventoryError("unreadable index")
        matched = bool(matches(self.record))
        self.calls.append(matched)
        return matched


def _record(
    nonce: str = "launch-1", host_pid: int = _HOST, start: str | None = _HOST_START,
    child_start: str | None = _CHILD_START,
) -> Any:
    return HostRecord(
        session_id="sid-r", port=0, nonce=nonce, host_pid=host_pid, child_pid=_CHILD,
        extra={"hosted_transport": "ssh", "host_process_start": start, "child_process_start": child_start},
    )


def _custody() -> HostedLaunchCustody:
    custody = HostedLaunchCustody()
    custody.spawned = PinnedSpawnedHost(
        local_port=0, host_pid=_HOST, child_pid=_CHILD, protocol_version=1, nonce="launch-1",
        host_start=_HOST_START, child_start=_CHILD_START,
    )
    return custody


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("record", "gone", "retired"),
    [
        (_record(), True, True),
        (_record(nonce="launch-2"), True, False),
        (_record(start="other-born"), True, False),
        (_record(child_start="other-child"), True, False),
        (_record(child_start=None), True, False),
        (_record(), False, None),
    ],
    ids=["same launch", "replacement reusing the Host pid", "Host pid reused", "child pid reused", "child pin absent",
         "launch not confirmed gone"],
)
async def test_the_index_record_retires_only_for_the_confirmed_same_launch(
    world: _World, record: Any, gone: bool, retired: bool | None,
) -> None:
    world.host_exits = world.child_exits = gone
    index = _Index(record, world=world)

    result = await _custody().reap(cast(Any, SimpleNamespace(_host_index=index)), "sid-r", "test")

    assert result is not None and result["reaped"] is gone
    if retired is None:
        assert index.calls == [] and result["cleanup_pending"] is True
    else:
        assert index.calls == [retired]
    assert all(thread is not threading.main_thread() for thread in index.threads)


@pytest.mark.asyncio
async def test_a_matching_record_is_marked_retiring_before_its_host_is_signalled(
    world: _World,
) -> None:
    world.host_exits = world.child_exits = False
    original = _record()
    index = _Index(original, world=world)
    custody = _custody()
    manager = cast(Any, SimpleNamespace(_host_index=index))

    first = await custody.reap(manager, "sid-r", "test")

    assert first is not None and first["cleanup_pending"] is True
    assert len(index.marks) == 1
    marked, signals_before = index.marks[0]
    assert signals_before == 0 and len(world.gated) == 1
    assert marked.extra["retiring"] is True and same_launch(marked, "launch-1", _HOST, _HOST_START)
    assert "retiring" not in original.extra

    # A retry that sends nothing commits nothing; the confirmed exit then
    # retires the marked record, which still names this launch.
    world.host_exits = world.child_exits = True
    second = await custody.reap(manager, "sid-r", "test")
    assert second is not None and second["reaped"] is True and len(index.marks) == 1
    assert index.calls == [True] and len(world.gated) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("readable", "markable"), [(False, True), (True, False)],
    ids=["unreadable index", "marker not committed"],
)
async def test_no_signal_is_sent_until_the_retiring_marker_commits(
    world: _World, readable: bool, markable: bool,
) -> None:
    index = _Index(_record(), readable=readable, markable=markable, world=world)
    custody = _custody()
    manager = cast(Any, SimpleNamespace(_host_index=index))

    first = await custody.reap(manager, "sid-r", "test")

    # Nothing is signalled, and the launch is held durably for the retry.
    assert world.gated == [] and world.raw_kills == [] and index.marks == []
    assert first is not None and first["reaped"] is False and first["cleanup_pending"] is True
    assert first["index_pending"] is True and custody.reaped is None
    assert hosted_cleanup_pending._path("sid-r", "launch-1").exists()
    with pytest.raises(hosted_cleanup_pending.HostedCleanupPendingError):
        hosted_cleanup_pending.require_settled("sid-r")

    # Once the marker commits, the retry signals the Host.
    index.readable = index.markable = True
    second = await custody.reap(manager, "sid-r", "test")
    assert len(index.marks) == 1 and index.marks[0][1] == 0 and len(world.gated) == 1
    assert second is not None and second["reaped"] is True and custody.reaped is second


@pytest.mark.asyncio
async def test_a_record_replaced_before_the_marker_commits_is_left_to_its_launch(
    world: _World,
) -> None:
    index = _Index(_record(), world=world)
    replacement = _record(nonce="launch-2")
    admit = index.admit

    def admit_then_replace(session_id: str) -> Any:
        current = admit(session_id)
        index.record = replacement  # Another launch is indexed before the fence.
        return current

    index.admit = admit_then_replace  # type: ignore[method-assign]

    result = await _custody().reap(cast(Any, SimpleNamespace(_host_index=index)), "sid-r", "test")

    # The re-read no longer names this launch: it is signalled, unmarked, and
    # the replacement's record stays.
    assert index.marks == [] and index.record is replacement and len(world.gated) == 1
    assert result is not None and result["reaped"] is True and index.calls == [False]


@pytest.mark.asyncio
async def test_an_unfinished_reap_is_retried_without_a_second_stop_signal(world: _World) -> None:
    world.host_exits = world.child_exits = False
    index = _Index(_record(), world=world)
    manager = cast(Any, SimpleNamespace(_host_index=index))
    custody = _custody()
    closed: list[bool] = []

    async def aclose() -> None:
        closed.append(True)

    cast(Any, custody.spawned).aclose = aclose

    first = await custody.reap(manager, "sid-r", "test")
    assert first is not None and first["cleanup_pending"] is True and custody.cleanup_pending
    assert custody.reaped is None and len(world.gated) == 1

    # The members exit after the grace; a retry only re-observes them, and
    # the index becomes unreadable before the record can be retired.
    world.host_exits = world.child_exits = True
    index.readable = False
    second = await custody.reap(manager, "sid-r", "test")
    assert second is not None and second["reaped"] is True and "cleanup_pending" not in second
    assert second["index_pending"] is True and custody.reaped is None
    assert not custody.cleanup_pending

    # The failed index retirement is retried; only then is the reap final.
    index.readable = True
    third = await custody.reap(manager, "sid-r", "test")
    assert third is not None and "index_pending" not in third and custody.reaped is third
    assert index.calls == [True]
    assert await custody.reap(manager, "sid-r", "test") is third

    assert len(world.gated) == 1 and world.raw_kills == []
    assert closed == [True]


def test_same_launch_needs_the_nonce_and_the_pinned_host_token() -> None:
    assert same_launch(_record(), "launch-1", _HOST, _HOST_START)
    assert not same_launch(_record(nonce="launch-2"), "launch-1", _HOST, _HOST_START)
    assert not same_launch(_record(start="other-born"), "launch-1", _HOST, _HOST_START)
    assert not same_launch(_record(host_pid=_HOST + 1), "launch-1", _HOST, _HOST_START)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", ["repeated", "every task"])
async def test_a_cancelled_launch_still_retains_the_host_its_worker_started(
    monkeypatch: pytest.MonkeyPatch, cancel: str,
) -> None:
    """4851907118: a cancel of the launching task itself keeps the worker's Host.

    A loop shutdown cancels every Task, the spawning one included, not only
    its waiter. The launch's worker thread keeps running regardless, so the
    custody still receives the Host it started once that worker returns.
    """
    from agent_bridge.session_host import spawner

    started, release = threading.Event(), threading.Event()
    handle = SimpleNamespace(
        port=1, host_pid=_HOST, child_pid=_CHILD, protocol_version=1, state_file="", proc=None,
    )

    def gated_launch(*_args: Any, **_kwargs: Any) -> Any:
        started.set()
        assert release.wait(10), "the test never released the launch"
        return handle

    monkeypatch.setattr(spawner, "launch_session_host", gated_launch)
    custody = HostedLaunchCustody()
    before = asyncio.all_tasks()
    task = asyncio.ensure_future(custody.spawn(["transport"], session_id="sid-c"))
    assert await asyncio.to_thread(started.wait, 10)
    for _ in range(3):
        if cancel == "every task":
            for pending in asyncio.all_tasks() - before:
                pending.cancel()
        else:
            task.cancel()
        await asyncio.sleep(0)
    assert not task.done() and custody.spawned is None
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert custody.spawned is not None and custody.spawned.host_pid == _HOST


# -- creation pinning ---------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("pins", [
    {"host_start": "h1", "child_start": "c1", "host_group_leader": True}, {},
])
async def test_the_local_spawner_carries_only_the_launchers_creation_pins(
    monkeypatch: pytest.MonkeyPatch, pins: dict[str, Any],
) -> None:
    from agent_bridge.session_host import spawner
    from agent_bridge.session_host.pinned_host import pinned_identities

    handle = SimpleNamespace(
        port=1, host_pid=_HOST, child_pid=_CHILD, protocol_version=1, state_file="", proc=None, **pins,
    )
    monkeypatch.setattr(spawner, "launch_session_host", lambda *a, **k: handle)

    spawned = await LocalSpawner().spawn(["transport"], session_id="sid-p")

    expected = ("h1", "c1", True) if pins else (None, None, False)
    assert pinned_identities(spawned) == expected


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX creation pinning")
def test_a_creation_token_is_pinned_only_for_an_unreaped_child() -> None:
    from agent_remote_driver.session_host.host_custody import created_start_token
    from agent_remote_driver.session_host.osutil import process_start_time

    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert created_start_token(proc) == process_start_time(proc.pid)
    finally:
        proc.kill()
        proc.wait()
    # Reaped: the pid may name anything now.
    assert created_start_token(proc) is None
    # Not this process's child: never pinned.
    assert created_start_token(SimpleNamespace(pid=os.getppid())) is None


def test_macos_confirms_the_created_child_through_the_native_observer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # macOS Pythons before 3.13 lack os.waitid; the token must not be dropped.
    from agent_procutil import _darwin_caller_owned as darwin
    from agent_remote_driver.session_host import host_custody

    observed: list[int] = []

    def observe(child: Any) -> None:
        observed.append(child.pid)
        if child.pid != 40:
            raise RuntimeError("native child custody is unconfirmed")

    monkeypatch.setattr(darwin, "observe_unreaped", observe)
    monkeypatch.setattr(host_custody, "process_start_time", lambda pid: f"born-{pid}")
    monkeypatch.setattr(sys, "platform", "darwin")

    assert host_custody.created_start_token(SimpleNamespace(pid=40)) == "born-40"
    assert host_custody.created_start_token(SimpleNamespace(pid=41)) is None
    assert observed == [40, 41]


class _WinHandle(int):
    closed = False


@pytest.mark.parametrize(
    ("process", "token"),
    [
        (SimpleNamespace(pid=7, _transport=SimpleNamespace(
            is_closing=lambda: False, _proc=SimpleNamespace(_handle=_WinHandle(11)))), "born-11"),
        (SimpleNamespace(pid=7, _handle=_WinHandle(12)), "born-12"),
        (SimpleNamespace(pid=7, _transport=SimpleNamespace(
            is_closing=lambda: True, _proc=SimpleNamespace(_handle=_WinHandle(13)))), None),
        (SimpleNamespace(pid=7, _transport=SimpleNamespace(is_closing=lambda: False, _proc=None)), None),
        (SimpleNamespace(pid=7, _handle=None), None),
        (SimpleNamespace(pid=7, _handle=SimpleNamespace(closed=True)), None),
    ],
    ids=["asyncio child, transport open", "Popen handle", "already-exited child, transport closed",
         "transport released its Popen", "closed Popen", "closed handle object"],
)
def test_a_windows_creation_token_is_read_only_through_the_held_creation_handle(
    monkeypatch: pytest.MonkeyPatch, process: Any, token: str | None,
) -> None:
    from agent_remote_driver.session_host import host_custody

    def no_pid_lookup(pid: int) -> str:
        raise AssertionError("a Windows creation token must never be looked up by pid")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(host_custody, "process_start_time", no_pid_lookup)
    monkeypatch.setattr(host_custody, "_handle_birth", lambda handle: f"windows:born-{int(handle)}")

    assert host_custody.created_start_token(process) == token


@pytest.mark.parametrize(
    ("reported_pid", "reported", "created", "pinned"),
    [
        (100, None, "born", "born"),
        (100, "born", "born", "born"),
        (100, "reused", "born", None),
        (100, "self", None, "self"),
        (200, "self", "born", "self"),
    ],
    ids=["Host reports none", "Host agrees", "Host disagrees", "no creation token",
         "Host re-forked"],
)
def test_the_creation_token_is_authoritative_for_a_host_the_launcher_created(
    reported_pid: int, reported: str | None, created: str | None, pinned: str | None,
) -> None:
    from agent_remote_driver.session_host.host_custody import pinned_identity

    data = {"pid": reported_pid, "host_process_start_time": reported, "process_group_leader": True}
    assert pinned_identity(data, 100, created)["host_start"] == pinned


# -- the real Host stops its own tree -------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="the Windows job ends the tree with the Host")
@pytest.mark.asyncio
@pytest.mark.parametrize("leader", [True, False], ids=["group leader", "contained"])
async def test_the_owner_stop_never_reaches_a_descendant_census(
    monkeypatch: pytest.MonkeyPatch, leader: bool,
) -> None:
    from agent_remote_driver.session_host import host as host_mod
    from agent_remote_driver.session_host import host_custody, osutil

    def census(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the owner stop must not enumerate or signal numeric descendants")

    monkeypatch.setattr(host_mod, "_tree_kill", census)
    monkeypatch.setattr(osutil, "kill_pid", census)
    monkeypatch.setattr(os, "kill", census)
    groups: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "killpg", lambda pgid, signum: groups.append((pgid, signum)))
    monkeypatch.setattr(host_custody, "is_group_leader", lambda: leader)
    events: list[str] = []
    monkeypatch.setattr(
        host_custody, "_arm_exit_deadline", lambda bound: events.append(f"deadline {bound}"),
    )

    class _Child:
        returncode: int | None = None

        def kill(self) -> None:
            events.append("child.kill")

    class _Host:
        async def _self_reap(self, reason: str) -> None:
            raise AssertionError("the owner stop must not use the census-based self-reap")

        async def close(self) -> None:
            events.append("host.close")

    await host_custody._owner_stop(_Host(), _Child())

    assert groups == ([(0, signal.SIGTERM)] if leader else [])
    assert events == ["deadline 30.0", "child.kill", "host.close"]

    reaped = _Child()
    reaped.returncode = 0
    events.clear()
    await host_custody._owner_stop(_Host(), reaped)
    assert events == ["deadline 30.0", "host.close"]


@pytest.mark.skipif(sys.platform == "win32", reason="the Windows job ends the tree with the Host")
@pytest.mark.asyncio
async def test_the_owner_stop_deadline_ends_a_teardown_that_outlasts_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_remote_driver.session_host import host_custody

    exits: list[int] = []
    exited = threading.Event()

    def record_exit(status: int) -> None:
        exits.append(status)
        exited.set()

    monkeypatch.setattr(os, "_exit", record_exit)
    monkeypatch.setattr(host_custody, "_OWNER_STOP_BOUND_S", 0.2)
    monkeypatch.setattr(host_custody, "is_group_leader", lambda: False)

    class _Host:
        async def close(self) -> None:
            return None

    async def stop_then_teardown() -> None:
        await host_custody._owner_stop(_Host(), None)
        # run_host's finalizer, waiting on pipes a descendant never releases.
        await asyncio.Event().wait()

    teardown = asyncio.ensure_future(stop_then_teardown())
    try:
        assert await asyncio.to_thread(exited.wait, 10)
    finally:
        teardown.cancel()
        await asyncio.gather(teardown, return_exceptions=True)
    assert exits == [128 + signal.SIGTERM]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX descendant cleanup")
@pytest.mark.asyncio
async def test_a_killed_child_is_reaped_while_a_descendant_holds_its_stdout(
    tmp_path: Path,
) -> None:
    if sys.platform == "win32":
        raise AssertionError("POSIX only")
    from agent_remote_driver.session_host.host_custody import reap_child

    marker = tmp_path / "descendant.pid"
    script = (
        "import subprocess, sys, time\n"
        "held = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(marker)!r}, 'w').write(str(held.pid))\n"
        "time.sleep(60)\n"
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script, stdout=asyncio.subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 10
        while not (marker.exists() and marker.read_text()):
            assert time.monotonic() < deadline, "descendant did not start"
            await asyncio.sleep(0.02)
        started = time.monotonic()
        await reap_child(child, grace=0.3)
        assert child.returncode is not None
        assert time.monotonic() - started < 5
    finally:
        if child.returncode is None:
            child.kill()
        if marker.exists() and marker.read_text():
            with contextlib.suppress(OSError):
                os.kill(int(marker.read_text()), signal.SIGKILL)



@pytest.fixture
def hosted_workspace(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    workspace = tmp_path / "workspace"
    (workspace / ".git").mkdir(parents=True)
    config = workspace / ".copilot-extensions" / "agent-worktrees" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("expose_agent: true\n", encoding="utf-8")
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR", raising=False)
    return workspace


@pytest.mark.skipif(sys.platform == "win32", reason="the Windows job ends the tree with the Host")
def test_a_real_host_stops_its_child_when_its_pinned_identity_is_signalled(
    tmp_path: Any, hosted_workspace: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_host.launcher import launch_session_host

    monkeypatch.setattr(hosted_transport_launch, "_REAP_GRACE_S", 15.0)
    handle = launch_session_host(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        state_dir=str(tmp_path / "hosts"), cwd=str(hosted_workspace), ready_timeout=15,
    )
    try:
        assert handle.host_start and handle.child_start

        retired = retire_launch(
            "sid-real", handle.nonce, host=(handle.host_pid, handle.host_start),
            child=(handle.child_pid, handle.child_start), group_leader=handle.host_group_leader,
        )

        assert retired.signalled == [handle.host_pid]
        assert retired.gone, retired.members
        assert not hosted_cleanup_pending._path("sid-real", handle.nonce).exists()
    finally:
        if handle.proc.poll() is None:
            handle.proc.kill()
        handle.proc.wait(timeout=10)


def _fail_hold(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    if failure == "write":
        def no_write(path: Any, entry: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(hosted_cleanup_pending, "_write", no_write)
    else:
        from single_instance_lease import AlreadyRunningError

        def busy(self: Any) -> None:
            raise AlreadyRunningError(Path("held-elsewhere.lock"), 4242)

        monkeypatch.setattr("single_instance_lease.SingleInstance.acquire", busy)
        monkeypatch.setattr(hosted_cleanup_pending, "_LEASE_TIMEOUT_S", 0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["write", "busy"], ids=["ledger write fails", "ledger busy"])
@pytest.mark.parametrize("indexed", [False, True], ids=["no index", "no record yet"])
async def test_an_unregistered_launch_is_signalled_only_once_its_hold_is_written(
    world: _World, monkeypatch: pytest.MonkeyPatch, failure: str, indexed: bool,
) -> None:
    """A start failing before registration has only its hold as durable intent."""
    world.host_exits = world.child_exits = False
    manager = cast(Any, SimpleNamespace(_host_index=_Index(None, world=world) if indexed else None))
    custody = _custody()
    with monkeypatch.context() as patched:
        _fail_hold(patched, failure)
        first = await custody.reap(manager, "sid-r", "test")

    assert world.gated == [] and world.raw_kills == []
    assert first is not None and first["reaped"] is False and custody.cleanup_pending
    assert custody.reaped is None

    # Once the hold is written, the retry stops the launch.
    world.host_exits = world.child_exits = True
    second = await custody.reap(manager, "sid-r", "test")
    assert len(world.gated) == 1 and second is not None and second["reaped"] is True


@pytest.mark.asyncio
async def test_a_cancelled_reap_waits_for_its_worker_and_keeps_its_outcome(
    world: _World,
) -> None:
    world.host_exits = world.child_exits = False
    index = _Index(_record(), world=world)
    entered, release = threading.Event(), threading.Event()
    admit = index.admit

    def slow_admit(session_id: str) -> Any:
        entered.set()
        release.wait(10)
        return admit(session_id)

    index.admit = slow_admit  # type: ignore[method-assign]
    custody = _custody()
    task = asyncio.ensure_future(custody.reap(cast(Any, SimpleNamespace(_host_index=index)), "sid-r", "t"))
    while not entered.is_set():
        await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.sleep(0.2)

    # The caller (and so its launch lock) is held until the worker finishes.
    assert not task.done() and world.gated == []
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(index.marks) == 1 and len(world.gated) == 1
    assert custody.cleanup_pending and hosted_cleanup_pending._path("sid-r", "launch-1").exists()


@pytest.mark.asyncio
async def test_a_deferred_reap_closes_the_connection_after_its_hold_without_terminate(
    world: _World,
) -> None:
    index = _Index(_record(), markable=False, world=world)
    custody = _custody()
    events: list[str] = []
    hold = hosted_cleanup_pending._path("sid-r", "launch-1")

    class _Sock:
        async def terminate(self) -> None:
            events.append("terminate")

        async def close(self) -> None:
            events.append(f"sock closed held={hold.exists()}")

    class _Streams:
        async def aclose(self) -> None:
            events.append(f"streams closed held={hold.exists()}")

    custody.retain_connection(_Sock())
    custody.retain_connection(_Streams())

    result = await custody.reap(cast(Any, SimpleNamespace(_host_index=index)), "sid-r", "test")

    assert result is not None and result["index_pending"] is True and world.gated == []
    assert events == ["streams closed held=True", "sock closed held=True"]
