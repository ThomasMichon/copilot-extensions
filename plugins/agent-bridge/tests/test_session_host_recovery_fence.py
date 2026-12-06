"""Recovery, reap and prune results never overwrite or delete a replacement launch.

Each awaited answer about a Session Host launch is applied against FRESH
durable state under the index lock, compared by launch identity, and cleans up
only the handles captured for the launch it inspected. A replacement written by
another bridge (a second ``HostIndex`` on the same file) or installed while the
old handles stop keeps its record, forward, relays and target locks.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from ssh_manager import SSHConfig

from agent_bridge.session_host.endpoints import endpoint_from_ssh_config
from agent_bridge.session_host.host_index import HostIndex, HostRecord, launch_identity
from agent_bridge.session_host.spawner import RemoteHostDeadError
from agent_bridge.session_host.ssh_destination import pinned_config
from agent_bridge.session_host.ssh_transport import REMOTE_DIR_SUFFIX
from agent_bridge.session_host_launch_fence import LaunchFencePendingError
from agent_bridge.spawn_target import SpawnTarget

_SPAWNER_FACTORY = "agent_bridge.session_host.ssh_spawner.ssh_spawner_from_endpoint"


def _mesh_endpoint() -> dict[str, Any]:
    destination = {
        "hostname": "machine-a.example", "port": "22", "user": "u",
        "machine_id": "0123456789abcdef0123456789abcdef",
    }
    config = pinned_config(SSHConfig(host_alias="mesh-a", user="u"), destination)
    return endpoint_from_ssh_config(
        config, 4242, 5555, kind="ssh", reverse_forwards=["4100:127.0.0.1:4100"],
        extra={"mesh_host": "mesh-a", "remote_dir": f"/home/u/{REMOTE_DIR_SUFFIX}",
               "ssh_destination": destination},
    )


def _record(nonce: str = "old-launch", *, boundary: str = "ssh", host_pid: int = 10) -> HostRecord:
    endpoint = _mesh_endpoint() if boundary == "ssh" else {"kind": boundary}
    return HostRecord(
        session_id="s1", port=5555, host_pid=host_pid, child_pid=host_pid + 1, nonce=nonce,
        boundary=boundary, created_at=100.0, endpoint=endpoint,
        extra={"remote_authority_v2": True},
    )


def _other_bridge(manager: Any) -> HostIndex:
    """A second bridge process's view of the same durable index."""
    return HostIndex(manager._host_index._path)


def _fresh(manager: Any) -> HostRecord | None:
    return HostIndex(manager._host_index._path).get("s1")


class _Handle:
    """A forward or relay supervisor double that records its teardown."""

    def __init__(self, on_stop: Any = None) -> None:
        self.stopped = 0
        self._on_stop = on_stop

    async def _stop(self) -> None:
        self.stopped += 1
        if self._on_stop is not None:
            await self._on_stop()

    async def cancel(self) -> None:
        await self._stop()

    async def stop(self) -> None:
        await self._stop()


def _session(manager: Any, target: SpawnTarget | None = None) -> Any:
    from agent_bridge.session_manager import Session

    target = target or SpawnTarget(type="ssh", host="mesh-a", project="proj", cwd="/w")
    session = Session("s1", "one", target, "ssh:mesh-a")
    session.acp_session_id = "acp-1"
    manager._sessions["s1"] = session
    return session


def _spawner(recover: Callable[[str], Awaitable[HostRecord | None]]) -> Any:
    class FakeSpawner:
        boundary = "ssh"

        def expect_record(self, record: Any) -> None:
            pass

        async def can_inspect_without_wake(self) -> bool:
            return True

        async def recover_record(self, session_id: str) -> HostRecord | None:
            return await recover(session_id)

    return FakeSpawner()


async def _outcome(outcome: str) -> HostRecord | None:
    if outcome == "dead":
        raise RemoteHostDeadError("dead")
    return _record() if outcome == "live" else None


# -- index primitives ----------------------------------------------------------


def test_apply_if_current_refuses_a_different_launch_without_writing(tmp_path: Path) -> None:
    index = HostIndex(tmp_path / "hosts.json")
    index.register(_record())
    other = HostIndex(tmp_path / "hosts.json")
    other.register(_record("other-launch"))
    before = (tmp_path / "hosts.json").read_bytes()

    assert index.apply_if_current("s1", _record(), None) is False
    assert index.apply_if_current("s1", _record(), _record("late")) is False
    assert index.holds_launch("s1", _record()) is False
    assert index.holds_launch("s1", _record("other-launch")) is True
    assert (tmp_path / "hosts.json").read_bytes() == before


def test_apply_if_current_keeps_durable_ownership_and_resume(tmp_path: Path) -> None:
    index = HostIndex(tmp_path / "hosts.json")
    owned = replace(_record(), owner_generation="gen-2", owner_pid=77, resume_on_reattach=True)
    index.register(owned)
    stale = _record()

    assert index.apply_if_current("s1", stale, replace(_record(), port=6000)) is True
    current = HostIndex(tmp_path / "hosts.json").get("s1")
    assert current is not None and current.port == 6000
    assert (current.owner_generation, current.owner_pid, current.resume_on_reattach) == (
        "gen-2", 77, True,
    )


def test_apply_if_current_retires_only_the_expected_launch(tmp_path: Path) -> None:
    path = tmp_path / "hosts.json"
    index = HostIndex(path)
    assert index.apply_if_current("s1", None, None) is True
    assert not path.exists()
    with pytest.raises(ValueError):
        index.apply_if_current("s1", None, replace(_record(), session_id="s2"))
    index.register(_record())
    assert index.apply_if_current("s1", _record(), None) is True
    assert HostIndex(path).get("s1") is None
    assert launch_identity(None) is None
    assert launch_identity(_record()) != launch_identity(_record(host_pid=20))


# -- startup recovery ----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["live", "dead", "missing"])
async def test_recovery_never_overwrites_another_bridges_replacement(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    _session(session_manager)
    session_manager._host_index.register(_record())
    old_fwd, old_relay = _Handle(), _Handle()
    session_manager._forwards["s1"] = old_fwd
    session_manager._relays["s1"] = [old_relay]
    replacement = replace(_record("other-bridge", host_pid=40), resume_on_reattach=True)
    written: list[HostRecord | None] = []

    async def recover(session_id: str) -> HostRecord | None:
        # The other bridge writes its replacement while this one is inspecting.
        other = _other_bridge(session_manager)
        other.register(replacement)
        written.append(HostIndex(other._path).get("s1"))
        return await _outcome(outcome)

    monkeypatch.setattr(_SPAWNER_FACTORY, lambda endpoint, **_kwargs: _spawner(recover))

    assert await session_manager._recover_remote_host_records() == 0

    current = _fresh(session_manager)
    assert current is not None
    assert launch_identity(current) == launch_identity(replacement)
    assert written == [current]
    assert "s1" not in session_manager._remote_recovery_inconclusive
    # A late outcome cleans nothing up either.
    assert (old_fwd.stopped, old_relay.stopped) == (0, 0)
    assert session_manager._forwards["s1"] is old_fwd


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["dead", "missing"])
async def test_replacement_installed_while_old_handles_stop_survives(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    _session(session_manager)
    session_manager._host_index.register(_record())
    new_fwd, new_relay = _Handle(), _Handle()
    replacement = _record("replacement", host_pid=40)

    async def install_replacement() -> None:
        _other_bridge(session_manager).register(replacement)
        session_manager._forwards["s1"] = new_fwd
        session_manager._relays["s1"] = [new_relay]

    old_fwd, old_relay = _Handle(on_stop=install_replacement), _Handle()
    session_manager._forwards["s1"] = old_fwd
    session_manager._relays["s1"] = [old_relay]

    async def recover(session_id: str) -> HostRecord | None:
        return await _outcome(outcome)

    monkeypatch.setattr(_SPAWNER_FACTORY, lambda endpoint, **_kwargs: _spawner(recover))

    await session_manager._recover_remote_host_records()

    assert (old_fwd.stopped, old_relay.stopped) == (1, 1)
    assert (new_fwd.stopped, new_relay.stopped) == (0, 0)
    assert session_manager._forwards["s1"] is new_fwd
    assert session_manager._relays["s1"] == [new_relay]
    current = _fresh(session_manager)
    assert current is not None and current.nonce == "replacement"


@pytest.mark.asyncio
async def test_retired_launch_stops_only_its_captured_handles(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _session(session_manager)
    session_manager._host_index.register(_record())
    old_fwd, old_relay, new_fwd = _Handle(), _Handle(), _Handle()
    session_manager._forwards["s1"] = old_fwd
    session_manager._relays["s1"] = [old_relay]

    async def recover(session_id: str) -> HostRecord | None:
        # A new forward for a launch not yet indexed appears during inspection.
        session_manager._forwards["s1"] = new_fwd
        raise RemoteHostDeadError("dead")

    monkeypatch.setattr(_SPAWNER_FACTORY, lambda endpoint, **_kwargs: _spawner(recover))

    await session_manager._recover_remote_host_records()

    assert _fresh(session_manager) is None
    assert (old_fwd.stopped, old_relay.stopped, new_fwd.stopped) == (1, 1, 0)
    assert session_manager._forwards["s1"] is new_fwd
    assert "s1" not in session_manager._relays


@pytest.mark.asyncio
async def test_refused_live_outcome_returns_a_lock_it_reclaimed(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _session(session_manager, SpawnTarget(type="command", container={"name": "box"}))
    session_manager._host_index.register(_record(boundary="container"))
    acquired: list[str] = []
    released: list[str] = []
    replacement = _record("other-bridge", boundary="container", host_pid=40)

    def acquire(sid: str, name: str) -> None:
        # Another bridge writes its replacement between the fence check and
        # the compare-and-apply.
        acquired.append(name)
        _other_bridge(session_manager).register(replacement)

    monkeypatch.setattr(session_manager, "_acquire_container_lock", acquire)
    monkeypatch.setattr(session_manager, "_release_container_lock", released.append)

    async def recover(session_id: str) -> HostRecord | None:
        return _record(boundary="container")

    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport.build_container_spawner",
        lambda *args, **kwargs: _spawner(recover),
    )

    await session_manager._recover_remote_host_records()

    current = _fresh(session_manager)
    assert current is not None and current.nonce == "other-bridge"
    assert acquired == ["box"]
    assert released == ["s1"]


# -- teardown and prune paths ----------------------------------------------------


@pytest.mark.asyncio
async def test_drop_forward_detaches_before_its_first_await(session_manager: Any) -> None:
    new_fwd = _Handle()

    async def install() -> None:
        session_manager._forwards["s1"] = new_fwd

    session_manager._forwards["s1"] = _Handle(on_stop=install)
    await session_manager._drop_forward("s1")
    assert session_manager._forwards["s1"] is new_fwd
    assert new_fwd.stopped == 0


def test_reap_leaves_a_replaced_launch_and_its_bridge_lock(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cleared: list[str] = []
    monkeypatch.setattr("agent_bridge.bridge_lock.remove_sync", cleared.append)
    monkeypatch.setattr(session_manager, "_schedule_remote_reap", lambda rec, reason: None)
    old = _record(boundary="codespace")
    session_manager._host_index.register(old)
    _other_bridge(session_manager).register(_record("other-bridge", boundary="codespace"))

    with pytest.raises(LaunchFencePendingError) as refused:
        session_manager._reap_host_record(old, "test")
    assert refused.value.superseded

    current = _fresh(session_manager)
    assert current is not None and current.nonce == "other-bridge"
    assert cleared == []

    session_manager._reap_host_record(current, "test")
    assert _fresh(session_manager) is None
    assert cleared == ["s1"]


@pytest.mark.parametrize("boundary", ["ssh", "codespace"])
def test_retire_reaped_record_is_fenced(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, boundary: str,
) -> None:
    cleared: list[str] = []
    released: list[str] = []
    monkeypatch.setattr("agent_bridge.bridge_lock.remove_sync", cleared.append)
    monkeypatch.setattr(session_manager, "_release_container_lock", released.append)
    old = _record(boundary=boundary)
    session_manager._host_index.register(old)
    newer = _record("other-bridge", boundary=boundary)
    _other_bridge(session_manager).register(newer)

    with pytest.raises(LaunchFencePendingError) as refused:
        session_manager._retire_reaped_record(old)
    assert refused.value.superseded
    assert cleared == [] and released == []
    assert _fresh(session_manager) is not None

    session_manager._retire_reaped_record(newer)
    assert _fresh(session_manager) is None
    assert cleared == ["s1"]
    assert released == (["s1"] if boundary == "ssh" else [])


@pytest.mark.asyncio
async def test_failed_reattach_prune_leaves_a_replacement_alone(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    released: list[str] = []
    monkeypatch.setattr(session_manager, "_release_container_lock", released.append)
    old = _record(boundary="codespace")
    session_manager._host_index.register(old)
    fwd = _Handle()
    session_manager._forwards["s1"] = fwd
    _other_bridge(session_manager).register(_record("other-bridge", boundary="codespace"))

    await session_manager._prune_failed_reattach(old)

    current = _fresh(session_manager)
    assert current is not None and current.nonce == "other-bridge"
    assert fwd.stopped == 0 and released == []

    await session_manager._prune_failed_reattach(current)
    assert _fresh(session_manager) is None
    assert fwd.stopped == 1 and released == ["s1"]
