"""Every launch-bound mutation goes through one fenced primitive.

``HostIndex.fenced_launch`` re-reads FRESH durable state under the index lock,
compares the launch identity and only then applies the mutation. Each
mutation site of the session manager is exercised against the same table of
failures: a replacement launch written by another bridge (a second
``HostIndex`` on the same file), a lock timeout, a read failure and a failed
flush. In every case the replacement (or the original record) survives with
its handles, and the session keeps its ownership.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from single_instance_lease import AlreadyRunningError
from ssh_manager import SSHConfig

from agent_bridge.session_host.endpoints import endpoint_from_ssh_config
from agent_bridge.session_host.host_index import (
    HostIndex,
    HostIndexFenceError,
    HostRecord,
    launch_identity,
)
from agent_bridge.session_host.ssh_destination import pinned_config
from agent_bridge.session_host.ssh_transport import REMOTE_DIR_SUFFIX
from agent_bridge.session_host_launch_fence import LaunchFencePendingError
from agent_bridge.session_manager import RemoteHostRecoveryPendingError, SessionStatus
from agent_bridge.spawn_target import SpawnTarget

FAILURES = ("superseded", "lock", "read", "flush")
# An admission-only fence (no retire or replacement) never flushes.
ADMISSION_FAILURES = ("superseded", "lock", "read")
_DEAD_PID = 999990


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


class _Proc:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.killed = 0

    def kill(self) -> None:
        self.killed += 1


class _Handle:
    """A forward or relay supervisor double that records every teardown path."""

    def __init__(self) -> None:
        self.stopped = 0
        self.nowait = 0
        self._proc = _Proc()

    async def cancel(self) -> None:
        self.stopped += 1

    async def stop(self) -> None:
        self.stopped += 1

    def stop_nowait(self) -> None:
        self.nowait += 1

    @property
    def touched(self) -> bool:
        return bool(self.stopped or self.nowait or self._proc.killed)


def _session(manager: Any, target: SpawnTarget | None = None) -> Any:
    from agent_bridge.session_manager import Session

    target = target or SpawnTarget(type="ssh", host="mesh-a", project="proj", cwd="/w")
    session = Session("s1", "one", target, "ssh:mesh-a")
    session.acp_session_id = "acp-1"
    manager._sessions["s1"] = session
    manager._db.create_session("s1", "one", None, "/w", "ssh", "idle", time.time())
    return session


def _broken(*_args: object, **_kwargs: object) -> None:
    raise OSError("unavailable")


@contextmanager
def _lock_timeout(*_args: object, **_kwargs: object) -> Iterator[None]:
    raise OSError("lock timeout")
    yield  # pragma: no cover


def _inject(manager: Any, failure: str, monkeypatch: pytest.MonkeyPatch, boundary: str) -> HostRecord:
    """Make the next fence fail; return the record that must survive it."""
    index = manager._host_index
    if failure == "superseded":
        replacement = _record("other-bridge", boundary=boundary, host_pid=_DEAD_PID - 20)
        _other_bridge(manager).register(replacement)
        return replacement
    if failure == "lock":
        monkeypatch.setattr(index, "_locked_index", _lock_timeout)
    elif failure == "read":
        monkeypatch.setattr(index, "_load_or_raise", _broken)
    else:
        monkeypatch.setattr(index, "_flush", _broken)
    current = _fresh(manager)
    assert current is not None
    return current


class _Effects:
    """Every session-keyed side effect a mutation site could perform."""

    def __init__(self, manager: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        self.forward = _Handle()
        self.relay = _Handle()
        manager._forwards["s1"] = self.forward
        manager._relays["s1"] = [self.relay]

        def record(name: str, result: object = None) -> Callable[..., Any]:
            def call(*_args: object, **_kwargs: object) -> object:
                self.calls.append(name)
                return result
            return call

        async def remote_reap(*_args: object, **_kwargs: object) -> bool:
            self.calls.append("remote_reap")
            return True

        monkeypatch.setattr("agent_bridge.bridge_lock.remove_sync", record("bridge_lock"))
        monkeypatch.setattr(
            "agent_remote_driver.session_host.osutil.kill_pid", record("kill_pid"),
        )
        monkeypatch.setattr(
            "agent_remote_driver.session_host.osutil.reap_zombie", record("reap_zombie"),
        )
        monkeypatch.setattr(manager, "_release_container_lock", record("container_lock"))
        monkeypatch.setattr(
            manager, "_release_unprotected_codespace_lock", record("codespace_lock"),
        )
        monkeypatch.setattr(manager, "_schedule_remote_reap", record("schedule_remote_reap"))
        monkeypatch.setattr(manager, "_remote_reap", remote_reap)

    def assert_untouched(self, manager: Any) -> None:
        assert self.calls == []
        assert not self.forward.touched
        assert not self.relay.touched
        assert manager._forwards.get("s1") is self.forward
        assert manager._relays.get("s1") == [self.relay]
        assert "s1" in manager._sessions


def _assert_survives(manager: Any, survivor: HostRecord) -> None:
    current = _fresh(manager)
    assert current is not None
    assert launch_identity(current) == launch_identity(survivor)


def _setup(
    manager: Any, monkeypatch: pytest.MonkeyPatch, boundary: str, *, host_pid: int = 10,
) -> tuple[Any, HostRecord, _Effects]:
    target = (
        SpawnTarget(type="local", project="proj", cwd="/w") if boundary == "local" else None
    )
    session = _session(manager, target)
    old = _record(boundary=boundary, host_pid=host_pid)
    manager._host_index.register(old)
    return session, old, _Effects(manager, monkeypatch)


# -- the primitive ---------------------------------------------------------------


def _index(tmp_path: Path) -> tuple[HostIndex, HostRecord]:
    index = HostIndex(tmp_path / "hosts.json")
    old = _record()
    index.register(old)
    return index, old


def _reason(call: Callable[[], object]) -> str:
    with pytest.raises(HostIndexFenceError) as raised:
        call()
    return raised.value.reason


def test_fenced_launch_reports_lock_timeouts_without_applying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    index, old = _index(tmp_path)
    applied: list[str] = []

    @contextmanager
    def held(*_args: object, **_kwargs: object) -> Iterator[None]:
        raise AlreadyRunningError(tmp_path / "hosts.lock", 1234)
        yield  # pragma: no cover

    for failing in (held, _lock_timeout):
        monkeypatch.setattr(index, "_locked_index", failing)
        assert _reason(lambda: index.fenced_launch(
            "s1", old, retire=True, apply=lambda: applied.append("x"),
        )) == "lock"
    assert applied == []
    assert HostIndex(index._path).get("s1") == old


def test_fenced_launch_refuses_an_unreadable_index(tmp_path: Path) -> None:
    index, old = _index(tmp_path)
    index._path.write_text("{not json")
    applied: list[str] = []
    assert _reason(lambda: index.fenced_launch(
        "s1", old, retire=True, apply=lambda: applied.append("x"),
    )) == "read"
    assert applied == []
    assert index._path.read_text() == "{not json"


def test_fenced_launch_compares_fresh_state_not_the_cache(tmp_path: Path) -> None:
    index, old = _index(tmp_path)
    replacement = _record("other-bridge", host_pid=40)
    HostIndex(index._path).register(replacement)
    assert index.get("s1") == old  # this bridge's cache is stale
    applied: list[str] = []
    assert _reason(lambda: index.fenced_launch(
        "s1", old, retire=True, apply=lambda: applied.append("x"),
    )) == "superseded"
    assert applied == []
    current = HostIndex(index._path).get("s1")
    assert current is not None and launch_identity(current) == launch_identity(replacement)


def test_fenced_launch_keeps_the_record_when_its_flush_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    index, old = _index(tmp_path)
    monkeypatch.setattr(index, "_flush", _broken)
    applied: list[str] = []
    assert _reason(lambda: index.fenced_launch(
        "s1", old, retire=True, apply=lambda: applied.append("x"),
    )) == "flush"
    assert applied == []
    assert HostIndex(index._path).get("s1") == old
    assert index.get("s1") == old


def test_fenced_launch_admits_an_absent_launch_only_when_asked(tmp_path: Path) -> None:
    index, old = _index(tmp_path)
    HostIndex(index._path).remove("s1")
    applied: list[str] = []
    assert _reason(lambda: index.fenced_launch("s1", old)) == "superseded"
    index.fenced_launch(
        "s1", old, retire=True, allow_absent=True, apply=lambda: applied.append("x"),
    )
    assert applied == ["x"]
    assert HostIndex(index._path).get("s1") is None


def test_fenced_replacement_keeps_durable_ownership(tmp_path: Path) -> None:
    index, _old = _index(tmp_path)
    other = HostIndex(index._path)
    other.set_resume_flag("s1", True)
    current = other.get("s1")
    assert current is not None
    replacement = _record("relaunch", host_pid=50)
    applied: list[str] = []
    index.fenced_launch(
        "s1", current, replacement=replacement, apply=lambda: applied.append("x"),
    )
    stored = HostIndex(index._path).get("s1")
    assert stored is not None and applied == ["x"]
    assert launch_identity(stored) == launch_identity(replacement)
    assert stored.owner_generation == current.owner_generation
    assert stored.owner_pid == current.owner_pid
    assert stored.resume_on_reattach is True
    assert replacement.resume_on_reattach is True


def test_fenced_launch_rejects_a_replacement_for_another_session(tmp_path: Path) -> None:
    index, old = _index(tmp_path)
    from dataclasses import replace

    with pytest.raises(ValueError):
        index.fenced_launch("s1", old, replacement=replace(old, session_id="s2"))
    assert HostIndex(index._path).get("s1") == old


# -- every mutation site against the same failure table -----------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_retire_reaped_record_raises_and_keeps_ownership(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    _session_obj, old, effects = _setup(session_manager, monkeypatch, "ssh")
    survivor = _inject(session_manager, failure, monkeypatch, "ssh")
    with pytest.raises(LaunchFencePendingError) as raised:
        session_manager._retire_reaped_record(old, lambda: effects.calls.append("also"))
    assert raised.value.reason == failure
    _assert_survives(session_manager, survivor)
    effects.assert_untouched(session_manager)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_reap_host_record_codespace_touches_no_handle_unadmitted(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    _session_obj, old, effects = _setup(session_manager, monkeypatch, "codespace")
    survivor = _inject(session_manager, failure, monkeypatch, "codespace")
    with pytest.raises(LaunchFencePendingError):
        session_manager._reap_host_record(old, "test")
    _assert_survives(session_manager, survivor)
    effects.assert_untouched(session_manager)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_reap_host_record_local_kills_only_an_admitted_launch(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    _session_obj, old, effects = _setup(
        session_manager, monkeypatch, "local", host_pid=_DEAD_PID,
    )
    survivor = _inject(session_manager, failure, monkeypatch, "local")
    with pytest.raises(LaunchFencePendingError):
        session_manager._reap_host_record(old, "test")
    _assert_survives(session_manager, survivor)
    if failure == "flush":
        # The admitted launch's own processes die; its record stays owned.
        assert effects.calls == ["kill_pid", "kill_pid", "reap_zombie", "reap_zombie"]
        effects.calls.clear()
    effects.assert_untouched(session_manager)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_reap_if_current_reports_an_unadmitted_reap(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    _session_obj, old, effects = _setup(session_manager, monkeypatch, "codespace")
    survivor = _inject(session_manager, failure, monkeypatch, "codespace")
    assert session_manager._reap_if_current(old, "test") is False
    _assert_survives(session_manager, survivor)
    effects.assert_untouched(session_manager)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_retire_index_launch_only_reports_supersession_as_false(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    _session_obj, old, effects = _setup(session_manager, monkeypatch, "ssh")
    survivor = _inject(session_manager, failure, monkeypatch, "ssh")

    def retire() -> bool:
        return bool(session_manager._retire_index_launch(
            old, apply=lambda: effects.calls.append("apply"),
        ))

    if failure == "superseded":
        assert retire() is False
    else:
        with pytest.raises(LaunchFencePendingError):
            retire()
    _assert_survives(session_manager, survivor)
    effects.assert_untouched(session_manager)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ADMISSION_FAILURES)
async def test_reap_remote_launch_stops_nothing_before_admission(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    session, old, effects = _setup(session_manager, monkeypatch, "ssh")
    survivor = _inject(session_manager, failure, monkeypatch, "ssh")
    with pytest.raises(LaunchFencePendingError):
        await session_manager._reap_remote_launch(session, old)
    _assert_survives(session_manager, survivor)
    effects.assert_untouched(session_manager)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_retire_mesh_record_holds_unless_superseded(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    _session_obj, old, effects = _setup(session_manager, monkeypatch, "ssh")
    survivor = _inject(session_manager, failure, monkeypatch, "ssh")
    await session_manager._retire_mesh_record(old, old.endpoint, "test")
    _assert_survives(session_manager, survivor)
    held = "s1" in session_manager._remote_recovery_inconclusive
    assert held is (failure != "superseded")
    assert effects.calls == ["remote_reap"]
    effects.calls.clear()
    effects.assert_untouched(session_manager)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_hold_inspected_spares_only_a_replacement(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    _session_obj, old, effects = _setup(session_manager, monkeypatch, "ssh")
    survivor = _inject(session_manager, failure, monkeypatch, "ssh")
    held = session_manager._hold_inspected(old, "s1")
    assert held is (failure != "superseded")
    assert ("s1" in session_manager._remote_recovery_inconclusive) is held
    _assert_survives(session_manager, survivor)
    effects.assert_untouched(session_manager)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_prune_failed_reattach_leaves_an_unadmitted_launch(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    _session_obj, old, effects = _setup(session_manager, monkeypatch, "codespace")
    survivor = _inject(session_manager, failure, monkeypatch, "codespace")
    await session_manager._prune_failed_reattach(old)
    _assert_survives(session_manager, survivor)
    effects.assert_untouched(session_manager)


class _ExitedClient:
    host_child_exit_code = 0

    def __init__(self) -> None:
        self.shutdowns = 0

    async def shutdown(self) -> None:
        self.shutdowns += 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_settle_exited_host_client_keeps_an_unadmitted_session(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    session, old, effects = _setup(session_manager, monkeypatch, "codespace")
    client = _ExitedClient()
    session.client = client
    status = session.status

    async def shutdown() -> None:
        # Fails only at fence time, so the cached still-current check passes.
        client.shutdowns += 1
        survivors.append(_inject(session_manager, failure, monkeypatch, "codespace"))

    survivors: list[HostRecord] = []
    monkeypatch.setattr(client, "shutdown", shutdown)
    await session_manager._settle_exited_host_client(session, old, client)
    assert client.shutdowns == 1
    _assert_survives(session_manager, survivors[0])
    assert session.client is client
    assert session.status == status != SessionStatus.STOPPED
    effects.assert_untouched(session_manager)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ADMISSION_FAILURES)
async def test_settle_dead_local_session_settles_only_an_admitted_launch(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    session, _old, effects = _setup(
        session_manager, monkeypatch, "local", host_pid=_DEAD_PID,
    )
    survivor = _inject(session_manager, failure, monkeypatch, "local")
    status = session.status
    assert await session_manager.settle_dead_local_session(session) is False
    _assert_survives(session_manager, survivor)
    assert session.status == status
    effects.assert_untouched(session_manager)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_prune_dead_hosts_keeps_an_unadmitted_record(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    _session_obj, _old, effects = _setup(
        session_manager, monkeypatch, "local", host_pid=_DEAD_PID,
    )
    survivor = _inject(session_manager, failure, monkeypatch, "local")
    session_manager._prune_dead_hosts()
    _assert_survives(session_manager, survivor)
    effects.assert_untouched(session_manager)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_end_session_retains_an_unadmitted_launch(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    _session_obj, _old, effects = _setup(session_manager, monkeypatch, "ssh")
    survivor = _inject(session_manager, failure, monkeypatch, "ssh")
    with pytest.raises(RemoteHostRecoveryPendingError):
        await session_manager._end_session_owned("s1")
    _assert_survives(session_manager, survivor)
    assert "s1" in session_manager._sessions
    assert session_manager._db.get_session("s1") is not None
    if failure == "flush":
        # This launch's own relays and remote Host were stopped; only the
        # retirement failed, so the record and session stay owned.
        assert effects.calls == ["remote_reap"]
        assert effects.relay.stopped == 1
        return
    effects.assert_untouched(session_manager)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ADMISSION_FAILURES)
async def test_grouping_failure_holds_only_the_inspected_launch(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    _session_obj, _old, effects = _setup(session_manager, monkeypatch, "ssh")
    survivors: list[HostRecord] = []

    def malformed(*_args: object, **_kwargs: object) -> bool:
        # The stale record is replaced (or the index fails) while grouping.
        survivors.append(_inject(session_manager, failure, monkeypatch, "ssh"))
        raise ValueError("malformed mesh record")

    monkeypatch.setattr("agent_bridge.session_host.ssh_spawner.group_mesh_record", malformed)
    await session_manager._recover_remote_host_records()
    assert len(survivors) == 1
    _assert_survives(session_manager, survivors[0])
    held = "s1" in session_manager._remote_recovery_inconclusive
    assert held is (failure != "superseded")
    effects.assert_untouched(session_manager)
