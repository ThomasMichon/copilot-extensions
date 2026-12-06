"""A launch replaced DURING an await is never mutated by the stale caller.

Every Session Host site that decides on a launch and then awaits follows one
rule (``session_host_launch_fence``): capture the inspected record, await,
re-read fresh durable state under the index lock fail-closed, and only then
detach exactly the captured handles and mutate index and session state;
processes and handles are stopped after the lock is released.

The table below drives each await point of each routed site and, while the
site is suspended there, makes the launch change underneath it: another
bridge indexes a replacement launch, writes a row this build cannot decode,
or the index lock, read or flush fails. In every case the stale caller
raises (or reports) pending recovery, publishes nothing, and leaves the
current durable row, its handles and the session's state alone.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_bridge.session_host.host_index import HostIndex, HostRecord, launch_identity
from agent_bridge.session_host_launch_fence import LaunchFencePendingError
from agent_bridge.session_manager import RemoteHostRecoveryPendingError, SessionStatus
from agent_bridge.spawn_target import SpawnTarget

_DEAD_PID = 999990
_MALFORMED: dict[str, Any] = {
    "session_id": "s1", "port": 7000, "host_pid": 70, "child_pid": 71,
    "nonce": "newer-writer", "field_from_a_newer_writer": True,
}


def _record(nonce: str = "old-launch", *, boundary: str, host_pid: int = 10) -> HostRecord:
    # A non-local record already carries its forwarded port, so a refresh
    # that returns the same port publishes without rewriting the record.
    endpoint = {} if boundary == "local" else {"kind": boundary, "local_port": 5555}
    return HostRecord(
        session_id="s1", port=5555, host_pid=host_pid, child_pid=host_pid + 1, nonce=nonce,
        boundary=boundary, created_at=100.0, endpoint=endpoint,
        extra={"remote_authority_v2": True},
    )


def _broken(*_args: object, **_kwargs: object) -> None:
    raise OSError("unavailable")


@contextmanager
def _lock_timeout(*_args: object, **_kwargs: object) -> Iterator[None]:
    raise OSError("lock timeout")
    yield  # pragma: no cover


class _Arm:
    """``arm()`` changes the launch underneath the site; ``check()`` proves it survived."""

    def __init__(
        self, manager: Any, failure: str, monkeypatch: pytest.MonkeyPatch, boundary: str,
    ) -> None:
        self.manager = manager
        self.failure = failure
        self.monkeypatch = monkeypatch
        self.boundary = boundary
        self.checks: list[Callable[[], None]] = []

    def __call__(self) -> None:
        assert not self.checks, "fired twice"
        manager, index = self.manager, self.manager._host_index
        path = index._path
        if self.failure in ("superseded", "replaced_here"):
            replacement = _record("other-bridge", boundary=self.boundary, host_pid=_DEAD_PID - 20)
            # ``replaced_here`` is this bridge's own recovery: its cache sees
            # the replacement too, so no cached read may stand in for the fence.
            (index if self.failure == "replaced_here" else HostIndex(path)).register(replacement)
            self.checks.append(lambda: _assert_identity(manager, replacement))
            return
        if self.failure == "malformed":
            raw = json.loads(path.read_text())
            raw["hosts"]["s1"] = dict(_MALFORMED)
            path.write_text(json.dumps(raw))
            self.checks.append(lambda: _assert_raw_row(manager, _MALFORMED))
            return
        current = HostIndex(path).get("s1")
        assert current is not None
        if self.failure == "lock":
            self.monkeypatch.setattr(index, "_locked_index", _lock_timeout)
        elif self.failure == "read":
            self.monkeypatch.setattr(index, "_load_or_raise", _broken)
        else:
            self.monkeypatch.setattr(index, "_flush", _broken)
        self.checks.append(lambda: _assert_identity(manager, current))

    def check(self) -> None:
        assert len(self.checks) == 1, "the await point was never reached"
        self.checks[0]()


def _assert_identity(manager: Any, survivor: HostRecord) -> None:
    current = HostIndex(manager._host_index._path).get("s1")
    assert current is not None
    assert launch_identity(current) == launch_identity(survivor)
    assert current.port == survivor.port


def _assert_raw_row(manager: Any, row: dict[str, Any]) -> None:
    assert json.loads(manager._host_index._path.read_text())["hosts"]["s1"] == row


class _Proc:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.killed = 0

    def kill(self) -> None:
        self.killed += 1


class _Handle:
    """A forward or relay double whose await points can run a hook."""

    def __init__(self, *, port: int = 5555, hook: Callable[[], None] | None = None) -> None:
        self.port = port
        self.hook = hook
        self.started = 0
        self.stopped = 0
        self.cancelled = 0
        self.nowait = 0
        self._proc = _Proc()
        self.is_alive = True

    def _run_hook(self) -> None:
        if self.hook is not None:
            hook, self.hook = self.hook, None
            hook()

    async def establish(self) -> int:
        await asyncio.sleep(0)
        self._run_hook()
        return self.port

    async def refresh(self) -> int:
        return await self.establish()

    async def start(self) -> None:
        self.started += 1
        await asyncio.sleep(0)
        self._run_hook()

    async def cancel(self) -> None:
        self.cancelled += 1

    async def stop(self) -> None:
        self.stopped += 1
        self._run_hook()

    def stop_nowait(self) -> None:
        self.nowait += 1

    @property
    def touched(self) -> bool:
        return bool(self.stopped or self.cancelled or self.nowait or self._proc.killed)


def _session(manager: Any, target: SpawnTarget) -> Any:
    from agent_bridge.session_manager import Session

    session = Session("s1", "one", target, f"{target.type}:p")
    session.acp_session_id = "acp-1"
    manager._sessions["s1"] = session
    manager._db.create_session("s1", "one", None, "/w", target.type, "idle", time.time())
    return session


class _Calls:
    """Process-level side effects; recording them proves none ran unadmitted."""

    def __init__(self, manager: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []

        def record(name: str) -> Callable[..., None]:
            def call(*_args: object, **_kwargs: object) -> None:
                self.calls.append(name)
            return call

        monkeypatch.setattr("agent_bridge.bridge_lock.remove_sync", record("bridge_lock"))
        monkeypatch.setattr("agent_remote_driver.session_host.osutil.kill_pid", record("kill_pid"))
        monkeypatch.setattr(
            "agent_remote_driver.session_host.osutil.reap_zombie", record("reap_zombie"),
        )
        monkeypatch.setattr(manager, "_release_container_lock", record("container_lock"))
        monkeypatch.setattr(
            manager, "_release_unprotected_codespace_lock", record("codespace_lock"),
        )
        monkeypatch.setattr(manager, "_schedule_remote_reap", record("schedule_remote_reap"))


def _old_client() -> Any:
    client = MagicMock()
    client.shutdown = AsyncMock()
    client.host_child_exit_code = 0
    return client


# -- the sites --------------------------------------------------------------------
#
# Each site sets itself up, arms ``fire`` at one await point, runs, and checks
# that the stale caller changed nothing it does not own.

Site = Callable[[Any, pytest.MonkeyPatch, str], Awaitable[None]]


def _setup(
    manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str, boundary: str,
    *, host_pid: int = 10, target: SpawnTarget | None = None,
) -> tuple[Any, HostRecord, _Arm, _Calls]:
    session = _session(manager, target or SpawnTarget(type="codespace", project="p", cwd="/w"))
    old = _record(boundary=boundary, host_pid=host_pid)
    manager._host_index.register(old)
    return session, old, _Arm(manager, failure, monkeypatch, boundary), _Calls(manager, monkeypatch)


async def _forward_establish(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """H2: a new forward established across the await is cancelled unpublished."""
    _session_obj, old, fire, calls = _setup(manager, monkeypatch, failure, "codespace")
    fwd = _Handle(port=6000, hook=fire)
    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.forward_from_endpoint", lambda _endpoint: fwd,
    )
    with pytest.raises(LaunchFencePendingError):
        await manager._ensure_forward(old)
    fire.check()
    assert fwd.cancelled == 1
    assert "s1" not in manager._forwards
    assert (old.port, old.endpoint.get("local_port")) == (5555, 5555)
    assert calls.calls == []


async def _forward_refresh(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """H2: an unchanged port still fences; the refreshed forward keeps its slot."""
    _session_obj, old, fire, calls = _setup(manager, monkeypatch, failure, "codespace")
    existing = _Handle(port=5555, hook=fire)
    manager._forwards["s1"] = existing
    with pytest.raises(LaunchFencePendingError):
        await manager._ensure_forward(old)
    fire.check()
    assert manager._forwards["s1"] is existing
    assert not existing.touched
    assert calls.calls == []


async def _relay_start(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """Relays started across the await are stopped, never published."""
    _session_obj, old, fire, calls = _setup(manager, monkeypatch, failure, "codespace")
    relay = _Handle(hook=fire)
    _relay_factory(monkeypatch, relay)
    with pytest.raises(LaunchFencePendingError):
        await manager._replace_relays_from_endpoint("s1", _relay_endpoint(), expected=old)
    fire.check()
    assert relay.started == 1 and relay.stopped == 1
    assert "s1" not in manager._relays
    assert calls.calls == []


async def _relay_prior_stop(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """The launch changes while its detached prior relay stops: nothing new is published."""
    _session_obj, old, fire, calls = _setup(manager, monkeypatch, failure, "codespace")
    prior = _Handle(hook=fire)
    manager._relays["s1"] = [prior]
    fresh = _Handle()
    _relay_factory(monkeypatch, fresh)
    with pytest.raises(LaunchFencePendingError):
        await manager._replace_relays_from_endpoint("s1", _relay_endpoint(), expected=old)
    fire.check()
    assert prior.stopped == 1  # detached while this launch was still admitted
    assert fresh.stopped == 1
    assert "s1" not in manager._relays
    assert calls.calls == []


async def _remote_reap(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """H3: an unconfirmed reap of a changed launch marks and stops nothing current."""
    session, old, fire, calls = _setup(manager, monkeypatch, failure, "codespace")
    old_relay = _Handle()
    manager._relays["s1"] = [old_relay]
    current_relay = _Handle()
    status = session.status

    async def remote_reap(*_args: object) -> bool:
        fire()
        manager._relays["s1"] = [current_relay]  # the current launch's own relay
        return False

    monkeypatch.setattr(manager, "_remote_reap", remote_reap)
    with pytest.raises(LaunchFencePendingError):
        await manager._reap_remote_launch(session, old)
    fire.check()
    assert old_relay.nowait == 1
    assert manager._relays["s1"] == [current_relay] and not current_relay.touched
    assert session.status == status != SessionStatus.FAILED
    assert calls.calls == []


async def _end_session(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """H4: a launch indexed while the held one's relays stop is never adopted."""
    session, _old, fire, calls = _setup(manager, monkeypatch, failure, "codespace")
    relay = _Handle(hook=fire)
    manager._relays["s1"] = [relay]
    reaped = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_remote_reap", reaped)
    with pytest.raises(LaunchFencePendingError):
        await manager._end_session_owned("s1")
    fire.check()
    assert relay.stopped == 1  # the held launch's own relay
    reaped.assert_not_awaited()
    assert manager._sessions.get("s1") is session
    assert manager._db.get_session("s1") is not None
    assert session.status != SessionStatus.ENDED
    assert calls.calls == []


def _reattach_mocks(
    monkeypatch: pytest.MonkeyPatch, fire: _Arm, *, raise_after: bool,
) -> Any:
    sock = SimpleNamespace(
        attach=AsyncMock(return_value=SimpleNamespace(child_pid=11)), close=AsyncMock(),
    )
    monkeypatch.setattr(
        "agent_remote_driver.session_host.client.SessionHostClient.connect",
        AsyncMock(return_value=sock),
    )
    streams = SimpleNamespace(
        reader=object(), writer=object(), child_exit_code=9, aclose=AsyncMock(),
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.acp_adapter.open_acp_streams", AsyncMock(return_value=streams),
    )
    new_client = MagicMock()
    new_client.shutdown = AsyncMock()

    async def start_streams(*_args: object, **_kwargs: object) -> None:
        fire()
        if raise_after:
            raise RuntimeError("child exited during start")

    new_client.start_streams = start_streams
    monkeypatch.setattr("agent_bridge.session_manager.AcpClient", lambda **_kwargs: new_client)
    return new_client


async def _check_reattach_refused(
    manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str, *, raise_after: bool,
) -> None:
    """M2: a dead child of a changed launch leaves the client and status alone."""
    session, old, fire, calls = _setup(
        manager, monkeypatch, failure, "local",
        target=SpawnTarget(type="local", project="p", cwd="/w"),
    )
    client = _old_client()
    session.client = client
    status = session.status
    new_client = _reattach_mocks(monkeypatch, fire, raise_after=raise_after)
    assert await manager._reattach_one(old, session, new_status=SessionStatus.IDLE) is False
    fire.check()
    assert session.client is client
    client.mark_host_child_exited.assert_not_called()
    if raise_after:
        new_client.mark_host_child_exited.assert_not_called()
    assert session.status == status
    assert calls.calls == []


async def _reattach_dead_child(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    await _check_reattach_refused(manager, monkeypatch, failure, raise_after=False)


async def _reattach_dead_child_raised(
    manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    await _check_reattach_refused(manager, monkeypatch, failure, raise_after=True)


async def _reattach_prune(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """A failed reattach prunes only a launch still indexed after the attempt."""
    _session_obj, old, fire, calls = _setup(
        manager, monkeypatch, failure, "local",
        target=SpawnTarget(type="local", project="p", cwd="/w"),
    )
    fwd, relay = _Handle(), _Handle()
    manager._forwards["s1"] = fwd
    manager._relays["s1"] = [relay]

    async def connect(*_args: object, **_kwargs: object) -> None:
        fire()
        raise OSError("refused")

    monkeypatch.setattr(
        "agent_remote_driver.session_host.client.SessionHostClient.connect", connect,
    )
    result = await manager._reattach_one(
        old, _session_obj, new_status=SessionStatus.IDLE, prune_on_fail=True,
    )
    assert result is False
    fire.check()
    assert manager._forwards["s1"] is fwd and manager._relays["s1"] == [relay]
    assert not fwd.touched and not relay.touched
    assert calls.calls == []


async def _settle_dead_local(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """M2: the launch changes while the dead turn is cancelled; nothing settles."""
    session, _old, fire, calls = _setup(
        manager, monkeypatch, failure, "local", host_pid=_DEAD_PID,
        target=SpawnTarget(type="local", project="p", cwd="/w"),
    )
    client = _old_client()
    session.client = client
    status = session.status

    async def turn() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            fire()
            raise

    session._prompt_task = asyncio.ensure_future(turn())
    await asyncio.sleep(0)
    assert await manager.settle_dead_local_session(session) is False
    fire.check()
    assert session.client is client
    client.mark_host_child_exited.assert_not_called()
    assert session.status == status
    assert calls.calls == []


async def _settle_exited_client(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """The launch changes while the exited client shuts down; nothing settles."""
    session, old, fire, calls = _setup(manager, monkeypatch, failure, "codespace")
    relay = _Handle()
    manager._relays["s1"] = [relay]
    client = _old_client()

    async def shutdown() -> None:
        fire()

    client.shutdown = shutdown
    session.client = client
    status = session.status
    await manager._settle_exited_host_client(session, old, client)
    fire.check()
    assert session.client is client and session.status == status
    assert manager._relays["s1"] == [relay] and not relay.touched
    assert calls.calls == []


def _relay_endpoint() -> dict[str, Any]:
    return {"kind": "codespace", "reverse_forwards": ["4100:127.0.0.1:4100"]}


def _relay_factory(monkeypatch: pytest.MonkeyPatch, relay: _Handle) -> None:
    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.relay_forwards_from_endpoint",
        lambda *_args, **_kwargs: [relay],
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.relay_ports_from_reverse_forwards",
        lambda _forwards: [4100],
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.endpoint_serving_probe_factory",
        lambda *_args, **_kwargs: (lambda _port: None),
    )


# Admission-only fences never flush, so a flush failure cannot reach them.
_ADMISSION = ("superseded", "replaced_here", "malformed", "lock", "read")
SITES: dict[str, tuple[Site, tuple[str, ...]]] = {
    "forward_establish": (_forward_establish, (*_ADMISSION, "flush")),
    "forward_refresh_same_port": (_forward_refresh, _ADMISSION),
    "relay_start": (_relay_start, _ADMISSION),
    "relay_prior_stop": (_relay_prior_stop, _ADMISSION),
    "remote_reap_unconfirmed": (_remote_reap, _ADMISSION),
    "end_session_relay_stop": (_end_session, _ADMISSION),
    "reattach_dead_child": (_reattach_dead_child, _ADMISSION),
    "reattach_dead_child_raised": (_reattach_dead_child_raised, _ADMISSION),
    "reattach_prune": (_reattach_prune, (*_ADMISSION, "flush")),
    "settle_dead_local": (_settle_dead_local, _ADMISSION),
    "settle_exited_client": (_settle_exited_client, (*_ADMISSION, "flush")),
}
CASES = [
    pytest.param(site, failure, id=f"{site}-{failure}")
    for site, (_fn, failures) in SITES.items()
    for failure in failures
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("site", "failure"), CASES)
async def test_a_launch_changed_during_an_await_is_left_alone(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, site: str, failure: str,
) -> None:
    run, _failures = SITES[site]
    await run(session_manager, monkeypatch, failure)


# -- locally replaced handles ----------------------------------------------------


@pytest.mark.asyncio
async def test_a_refresh_never_overwrites_a_forward_installed_meanwhile(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _session_obj, old, _fire, calls = _setup(
        session_manager, monkeypatch, "superseded", "codespace",
    )
    other = _Handle()

    def install_other() -> None:
        session_manager._forwards["s1"] = other

    existing = _Handle(port=6000, hook=install_other)
    session_manager._forwards["s1"] = existing
    with pytest.raises(LaunchFencePendingError):
        await session_manager._ensure_forward(old)
    assert session_manager._forwards["s1"] is other and not other.touched
    assert existing.cancelled == 1  # detached by its owner, so it is ours to stop
    _assert_identity(session_manager, old)
    assert calls.calls == []


@pytest.mark.asyncio
async def test_an_unconfirmed_reap_of_the_held_launch_still_marks_it_failed(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, old, _fire, _calls = _setup(session_manager, monkeypatch, "superseded", "codespace")
    monkeypatch.setattr(session_manager, "_remote_reap", AsyncMock(return_value=False))
    with pytest.raises(RemoteHostRecoveryPendingError) as raised:
        await session_manager._reap_remote_launch(session, old)
    assert not isinstance(raised.value, LaunchFencePendingError)
    assert session.status == SessionStatus.FAILED
    _assert_identity(session_manager, old)


# -- M1: process and handle teardown never runs under the index lock ---------------


def _track_lock(manager: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    index = manager._host_index
    original = index._locked_index
    state = {"depth": 0}

    @contextmanager
    def tracked(*args: object, **kwargs: object) -> Iterator[None]:
        with original(*args, **kwargs):
            state["depth"] += 1
            try:
                yield
            finally:
                state["depth"] -= 1

    monkeypatch.setattr(index, "_locked_index", tracked)
    return state


def _track_teardown(
    manager: Any, monkeypatch: pytest.MonkeyPatch, state: dict[str, int],
) -> list[tuple[str, bool]]:
    seen: list[tuple[str, bool]] = []
    original = manager._kill_launch_handles_sync

    def kill_handles(fwd: Any, relays: tuple[Any, ...]) -> None:
        seen.append(("handles", state["depth"] > 0))
        original(fwd, relays)

    def kill_pid(*_args: object, **_kwargs: object) -> None:
        seen.append(("kill_pid", state["depth"] > 0))

    monkeypatch.setattr(manager, "_kill_launch_handles_sync", kill_handles)
    monkeypatch.setattr("agent_remote_driver.session_host.osutil.kill_pid", kill_pid)
    return seen


async def _teardown_reap_codespace(manager: Any, session: Any, old: HostRecord) -> None:
    manager._reap_host_record(old, "test")


async def _teardown_reap_local(manager: Any, session: Any, old: HostRecord) -> None:
    manager._reap_host_record(old, "test")


async def _teardown_settle_exited(manager: Any, session: Any, old: HostRecord) -> None:
    client = _old_client()
    session.client = client
    await manager._settle_exited_host_client(session, old, client)


async def _teardown_remote_launch(manager: Any, session: Any, old: HostRecord) -> None:
    await manager._reap_remote_launch(session, old)


async def _teardown_end_container(manager: Any, session: Any, old: HostRecord) -> None:
    await manager._end_session_owned("s1")


TEARDOWNS: dict[str, tuple[str, Callable[..., Awaitable[None]], str]] = {
    "reap_host_record_codespace": ("codespace", _teardown_reap_codespace, "handles"),
    "reap_host_record_local": ("local", _teardown_reap_local, "kill_pid"),
    "settle_exited_host_client": ("codespace", _teardown_settle_exited, "handles"),
    "reap_remote_launch": ("codespace", _teardown_remote_launch, "handles"),
    "end_session_container_removed": ("container", _teardown_end_container, "handles"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(TEARDOWNS))
async def test_teardown_runs_only_after_the_index_lock_is_released(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    boundary, run, kind = TEARDOWNS[name]
    target = {
        "local": SpawnTarget(type="local", project="p", cwd="/w"),
        "container": SpawnTarget(
            type="container", project="p", cwd="/w",
            container={"authoritative_identity_removed": True},
        ),
    }.get(boundary)
    session, old, _fire, _calls = _setup(
        session_manager, monkeypatch, "superseded", boundary, target=target,
    )
    relay = _Handle()
    if boundary != "local":
        session_manager._forwards["s1"] = _Handle()
        session_manager._relays["s1"] = [relay]
    monkeypatch.setattr(session_manager, "_remote_reap", AsyncMock(return_value=True))
    state = _track_lock(session_manager, monkeypatch)
    seen = _track_teardown(session_manager, monkeypatch, state)
    await run(session_manager, session, old)
    assert seen and all(held is False for _kind, held in seen), seen
    assert kind in {k for k, _held in seen}
    if boundary != "local":
        assert "s1" not in session_manager._forwards
        assert relay.touched
