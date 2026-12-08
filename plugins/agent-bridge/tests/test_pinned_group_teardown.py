"""A plain local launch's process group is torn down by its pin (4845486989).

A Session Host leads the process group its child and the child's tool and MCP
descendants run in. Only Linux finds those descendants by parentage; on macOS
``kill_pid`` reaches the pid alone. So a launch there is confirmed gone only
once that group -- force-killed while its leader still proves it -- is seen
empty, and a launch whose group is unknown is never confirmed gone.
"""

from __future__ import annotations

import os
import signal
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from agent_bridge import procgroup
from agent_bridge import session_host_launch_fence as fence
from agent_bridge.session_host.host_index import HostRecord
from agent_bridge.session_host.pinned_host import PinnedSpawnedHost
from agent_bridge.session_host_launch_custody import _reap_unindexed_local_launch
from agent_bridge.session_manager import SessionManager

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX process groups; Windows uses the Host's job",
)

_HOST, _CHILD, _TOOL = 4242, 4243, 4244
_SIGKILL = int(getattr(signal, "SIGKILL", 9))


class _Group:
    """The Host's group: Host, child and a tool the child started.

    ``kill_pid`` reaches its pid alone, as on macOS. A ``stubborn`` member
    (one running as another user) survives the group signal.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
        self.alive = {_HOST: True, _CHILD: True, _TOOL: True}
        self.stubborn: set[int] = set()
        self.group_kills: list[tuple[int, int]] = []
        self.pid_kills: list[int] = []
        monkeypatch.setattr(fence, "sys", SimpleNamespace(platform=platform))
        monkeypatch.setattr(procgroup, "sys", SimpleNamespace(platform=platform))
        monkeypatch.setattr(os, "killpg", self.killpg)
        monkeypatch.setattr("agent_remote_driver.session_host.osutil.kill_pid", self.kill_pid)
        monkeypatch.setattr("agent_remote_driver.session_host.osutil.reap_zombie", lambda _p: None)
        monkeypatch.setattr(
            "agent_bridge.hosted_transport_launch._reap_original_host", lambda *_a: None,
        )
        monkeypatch.setattr("zdd.diagnostics._pid_alive", lambda pid: self.alive.get(pid, False))
        monkeypatch.setattr(
            "zdd.diagnostics.process_start_time",
            lambda pid: f"tok-{pid}" if self.alive.get(pid) else None,
        )
        monkeypatch.setattr(fence, "_is_zombie", lambda _pid: None)

    def kill_pid(self, pid: int, **_kwargs: object) -> None:
        self.pid_kills.append(pid)
        self.alive[pid] = False

    def killpg(self, pgid: int, sig: int) -> None:
        assert pgid == _HOST
        if sig == 0:
            if not any(self.alive.values()):
                raise ProcessLookupError
            return
        self.group_kills.append((pgid, sig))
        for pid in self.alive:
            if pid not in self.stubborn:
                self.alive[pid] = False


@pytest.fixture
def darwin(monkeypatch: pytest.MonkeyPatch) -> _Group:
    return _Group(monkeypatch, "darwin")


def _spawned(*, leader: bool) -> PinnedSpawnedHost:
    return PinnedSpawnedHost(
        local_port=49_980, host_pid=_HOST, child_pid=_CHILD, protocol_version=1,
        host_start=f"tok-{_HOST}", child_start=f"tok-{_CHILD}", host_group_leader=leader,
    )


def _record(**extra: Any) -> HostRecord:
    return HostRecord(
        session_id="s1", port=49_981, host_pid=_HOST, child_pid=_CHILD, nonce="launch",
        boundary="local", created_at=1.0, endpoint={},
        extra={"host_process_start": f"tok-{_HOST}", "child_process_start": f"tok-{_CHILD}",
               **extra},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stubborn", [False, True], ids=["group-emptied", "member-survives"])
async def test_an_unindexed_macos_rollback_kills_the_hosts_group(
    darwin: _Group, stubborn: bool,
) -> None:
    if stubborn:
        darwin.stubborn.add(_TOOL)
    gone, interrupted = await _reap_unindexed_local_launch(_spawned(leader=True))
    assert darwin.group_kills == [(_HOST, _SIGKILL)]
    assert darwin.alive[_TOOL] is stubborn
    assert (gone, interrupted) == (not stubborn, False)


@pytest.mark.asyncio
async def test_a_macos_launch_without_its_group_is_never_confirmed_gone(darwin: _Group) -> None:
    gone, _ = await _reap_unindexed_local_launch(_spawned(leader=False))
    assert darwin.group_kills == []
    assert darwin.pid_kills == [_CHILD, _HOST]
    assert darwin.alive[_TOOL]
    assert gone is False


@pytest.mark.parametrize(
    ("extra", "platform", "grouped", "gone"),
    [
        ({"host_group_leader": True}, "darwin", True, True),
        ({}, "darwin", True, True),
        ({"host_group_leader": False}, "darwin", False, False),
        ({"host_group_leader": False}, "linux", False, True),
    ],
    ids=["leader", "legacy-record", "not-a-leader-macos", "not-a-leader-linux"],
)
def test_an_indexed_plain_launch_is_stopped_with_its_group(
    monkeypatch: pytest.MonkeyPatch, extra: dict[str, Any], platform: str,
    grouped: bool, gone: bool,
) -> None:
    """A record from before leadership was recorded is taken as a leader."""
    world = _Group(monkeypatch, platform)
    assert fence._stop_local_launch(_record(**extra)) is gone
    assert world.group_kills == ([(_HOST, _SIGKILL)] if grouped else [])


def test_a_group_led_by_another_process_is_never_signalled(darwin: _Group) -> None:
    darwin.alive[_HOST] = False  # the leader exited; its pid may since name another process
    assert fence._stop_local_launch(_record(host_group_leader=True)) is False
    assert darwin.group_kills == []


@pytest.mark.parametrize("leader", [True, False])
def test_a_local_registration_records_whether_the_host_leads_its_group(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch, leader: bool,
) -> None:
    monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda pid: f"tok-{pid}")
    session_manager._host_index = SimpleNamespace(register=lambda _rec: None)
    rec = session_manager._register_host_launch(_spawned(leader=leader), "s1")
    assert rec.extra["host_group_leader"] is leader
