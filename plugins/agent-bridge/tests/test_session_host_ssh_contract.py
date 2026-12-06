"""Observation x caller contract for far-side mesh SSH Session Hosts.

Every far-side observation the bridge can make about an earlier Host -- a live
or exited Host, a reboot, a missing or foreign authority, malformed probe
output, an unreachable machine, a probe timeout, destination drift, an
unresolvable profile -- is one row of :data:`ROWS`. Each row states the
action every caller must take:

* launch (spawn, with and without an indexed record): ``launch`` or ``refuse``
  (:class:`RemoteSpawnCleanupPendingError`);
* recovery (startup and reattach): ``adopt``, ``dead``/``missing`` (the only
  outcomes that prune the record) or ``hold`` (record kept, session marked
  inconclusive);
* stop (explicit stop, launch rollback and the idle/terminate reap):
  ``stopped`` / ``gone`` (ownership released) or ``held`` / ``unconfirmed``
  (record and locks kept).

The table is the spec: every non-definitive observation must hold ownership,
refuse a relaunch, never prune and never send TERMINATE. The fuzz cases at the
end mutate each probe field to every wrong JSON shape and check the same
invariants. Far-side commands are asserted read-only throughout.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast

import pytest
from ssh_manager import SSHConfig, SSHProfileResolutionError

from agent_bridge.session_host import ssh_spawner as ssh_spawner_module
from agent_bridge.session_host.host_index import HostRecord
from agent_bridge.session_host.spawner import (
    CodeSpaceSpawner,
    RemoteHostDeadError,
    RemoteSpawnCleanupPendingError,
)
from agent_bridge.session_host.ssh_destination import SshDestinationError, SshTransportError
from agent_bridge.session_host.ssh_probe import PROBE_MARKER
from agent_bridge.session_host.ssh_spawner import MeshSshSpawner, stop_mesh_host_record
from agent_bridge.spawn_target import SpawnTarget

STATE = "/home/u/.agent-bridge/session-hosts/host-s1.json"
REMOTE_DIR = "/home/u/.cache/agent-bridge/session-host"
DESTINATION = {
    "hostname": "machine-a.example", "port": "22", "user": "u",
    "machine_id": "0123456789abcdef0123456789abcdef",
}
ENDPOINT: dict[str, Any] = {
    "kind": "ssh", "remote_port": 4242, "local_port": 0, "remote_dir": REMOTE_DIR,
    "ssh_destination": DESTINATION,
    "ssh": {
        "host_alias": "mesh-a", "user": "u",
        "extra_options": {"HostName": "machine-a.example", "Port": "22"},
    },
}
_FORBIDDEN = ("kill", "unlink", "remove(", "rm ")
_TRANSPORT_FACTORY = "agent_bridge.session_host.ssh_transport.ssh_transport_from_endpoint"
_SPAWNER_FACTORY = "agent_bridge.session_host.ssh_spawner.ssh_spawner_from_endpoint"
_REAL_STOP = ssh_spawner_module.stop_mesh_host
_STOP_BUDGET = 0.3
_SENT = ("establish", "attach", "terminate")

Output = str | BaseException


def _authority(**overrides: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "version": 2, "session_id": "s1", "pid": 100, "host_pid": 100, "child_pid": 101,
        "port": 4242, "state": "running", "nonce": "n", "boot_id": "boot",
        "host_start_ticks": "1", "child_start_ticks": "2",
        "reverse_forwards": [], "protocol_version": 1,
    }
    state.update(overrides)
    return state


def _probe(
    procs: dict[int, tuple[str, str]], *, record: dict[str, Any] | None = None,
    status: str | None = None, boot_id: str = "boot",
) -> dict[str, Any]:
    return {
        "marker": PROBE_MARKER,
        "authority": status or ("absent" if record is None else "present"),
        "record": record,
        "boot_id": boot_id,
        "procs": {
            str(pid): {"status": state, "ticks": ticks}
            for pid, (state, ticks) in procs.items()
        },
    }


def _out(
    procs: dict[int, tuple[str, str]], *, probe_boot: str = "boot",
    status: str | None = None, absent: bool = False, **authority: Any,
) -> str:
    record = None if absent or status else _authority(**authority)
    return json.dumps(_probe(procs, record=record, status=status, boot_id=probe_boot))


LIVE = {100: ("present", "1"), 101: ("present", "2")}
GONE = {100: ("absent", ""), 101: ("zombie", "2")}
BOTH_ABSENT = {100: ("absent", ""), 101: ("absent", "")}
HOST_ONLY = {100: ("present", "1"), 101: ("absent", "")}
CHILD_ONLY = {100: ("absent", ""), 101: ("present", "2")}
EXITED = _out(GONE)


@dataclass(frozen=True)
class Row:
    """One far-side observation and the action each caller must take."""

    id: str
    outputs: tuple[Output, ...]
    spawn_fresh: str
    spawn_expected: str
    recover: str
    stop: str


def _held(id: str, *outputs: Output, spawn_fresh: str = "refuse") -> Row:
    """A non-definitive observation: hold everything, send nothing."""
    return Row(id, outputs, spawn_fresh, "refuse", "hold", "held")


ROWS: tuple[Row, ...] = (
    # Definitive: a live Host for this launch.
    Row("live", (_out(LIVE), EXITED), "refuse", "refuse", "adopt", "stopped"),
    Row(
        "live-child-exited",
        (_out(HOST_ONLY, state="child_exited"), _out(BOTH_ABSENT, state="child_exited")),
        "refuse", "refuse", "adopt", "stopped",
    ),
    Row("live-never-exits", (_out(LIVE),), "refuse", "refuse", "adopt", "unconfirmed"),
    # A live Host of another launch of this session: recovery keeps (never
    # prunes) it; stop never touches a launch it was not asked to stop.
    Row("live-other-nonce", (_out(LIVE, nonce="m"),), "refuse", "refuse", "adopt", "held"),
    # A live Host whose optional fields cannot be trusted for a re-forward:
    # recovery holds; the explicit stop still asks it to exit.
    Row(
        "live-bad-relay-spec",
        (_out(LIVE, reverse_forwards=["0.0.0.0:1:2"]), EXITED),
        "refuse", "refuse", "hold", "stopped",
    ),
    # Definitive: every recorded process is proven gone.
    Row("dead", (_out(GONE),), "launch", "launch", "dead", "gone"),
    Row(
        "dead-zombies", (_out({100: ("zombie", "1"), 101: ("zombie", "2")}),),
        "launch", "launch", "dead", "gone",
    ),
    Row("dead-rebooted", (_out(LIVE, probe_boot="new-boot"),), "launch", "launch", "dead", "gone"),
    Row(
        "dead-after-child-exited", (_out(BOTH_ABSENT, state="child_exited"),),
        "launch", "launch", "dead", "gone",
    ),
    # No authority: releasable only when the indexed PIDs are proven gone.
    Row("no-authority-pids-gone", (_out(GONE, absent=True),), "launch", "launch", "missing", "held"),
    _held("no-authority-pids-live", _out(LIVE, absent=True), spawn_fresh="launch"),
    _held("no-authority-no-boot-id", _out(GONE, absent=True, probe_boot=""), spawn_fresh="launch"),
    _held(
        "no-authority-pids-unlisted", json.dumps(_probe({})), spawn_fresh="launch",
    ),
    # Authority present but not this session's, or unusable.
    _held("foreign-session", _out(LIVE, session_id="s2")),
    _held("authority-malformed", _out(LIVE, status="malformed")),
    _held("authority-unreadable", _out(LIVE, status="unreadable")),
    _held("authority-skipped", _out(LIVE, status="skipped")),
    _held("authority-host-pid-text", _out(LIVE, host_pid="100")),
    _held("authority-empty-boot-id", _out(LIVE, boot_id="")),
    _held("authority-stopped-but-running", _out(LIVE, state="stopped")),
    # Process evidence that proves neither life nor death.
    _held("start-time-mismatch", _out({100: ("present", "9"), 101: ("present", "2")})),
    _held("no-boot-id-processes-live", _out(LIVE, probe_boot="")),
    _held("no-boot-id-processes-gone", _out(GONE, probe_boot="")),
    _held("lone-host-survivor", _out(HOST_ONLY)),
    _held("lone-child-survivor", _out(CHILD_ONLY)),
    _held("pids-unlisted", _out({})),
    _held("pids-unreadable", _out({100: ("unreadable", ""), 101: ("unreadable", "")})),
    # Probe output that cannot be read.
    _held("output-not-json", "not json"),
    _held("output-foreign-marker", json.dumps({"marker": "other"})),
    _held("output-truncated", EXITED[: len(EXITED) // 2]),
    # The machine itself cannot be inspected.
    _held("unreachable", ConnectionError("no route to host")),
    _held(
        "connection-lost",
        SshTransportError("the mesh SSH Session Host probe lost its SSH connection"),
    ),
    _held("probe-timeout", asyncio.TimeoutError()),
    _held("destination-drift", SshDestinationError("alias now resolves elsewhere")),
    _held("profile-unresolvable", SSHProfileResolutionError("profile removed")),
)
_IDS = [row.id for row in ROWS]


def _fresh(outputs: tuple[Output, ...]) -> list[Output]:
    return [
        type(output)(*output.args) if isinstance(output, BaseException) else output
        for output in outputs
    ]


class _FakeTransport:
    """Far-side double answering each probe from a scripted sequence."""

    boundary = "ssh"

    def __init__(self, outputs: tuple[Output, ...]) -> None:
        self.outputs = _fresh(outputs)
        self.commands: list[str] = []

    async def run(self, command: str, *, timeout: float = 60.0) -> tuple[int, str, str]:
        self.commands.append(command)
        output = self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]
        if isinstance(output, BaseException):
            raise output
        return 0, output, ""

    async def home_dir(self) -> str:
        return "/home/u"

    def ssh_config(self) -> SSHConfig:
        return SSHConfig(host_alias="mesh-a", user="u")

    def endpoint_extra(self) -> dict[str, Any]:
        return {"remote_dir": REMOTE_DIR}

    def reverse_forwards(self) -> list[str]:
        return []

    def assert_read_only(self) -> None:
        for command in self.commands:
            assert not any(word in command for word in _FORBIDDEN), command


class _FakeForward:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def establish(self) -> int:
        self.log.append("establish")
        return 6000

    async def cancel(self) -> None:
        self.log.append("cancel")


class _FakeClient:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def attach(self, last_acked: int = 0, *, nonce: bytes = b"") -> None:
        self.log.append("attach")

    async def terminate(self) -> None:
        self.log.append("terminate")

    async def frames(self) -> AsyncIterator[Any]:
        frames: tuple[Any, ...] = ()
        for frame in frames:
            yield frame

    async def close(self) -> None:
        self.log.append("close")


def _factories(log: list[str]) -> dict[str, Any]:
    async def client(port: int) -> _FakeClient:
        return _FakeClient(log)

    def forward(config: SSHConfig, port: int) -> _FakeForward:
        return _FakeForward(log)

    return {"forward_factory": forward, "client_factory": client}


@pytest.fixture(autouse=True)
def _fast_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ssh_spawner_module, "_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(ssh_spawner_module, "_PROBE_TIMEOUT_FLOOR", 0.01)


def _route_stops(monkeypatch: pytest.MonkeyPatch, log: list[str]) -> None:
    """Make every internal stop use fake forwards/clients and a short budget."""
    monkeypatch.setattr(
        ssh_spawner_module, "stop_mesh_host",
        functools.partial(_REAL_STOP, timeout=_STOP_BUDGET, **_factories(log)),
    )


def _spawner(transport: _FakeTransport) -> MeshSshSpawner:
    return MeshSshSpawner(cast(Any, transport), remote_dir=REMOTE_DIR)


def _indexed() -> HostRecord:
    return HostRecord(
        session_id="s1", port=4242, host_pid=100, child_pid=101, state_file=STATE,
        nonce="n", boundary="ssh", endpoint=copy.deepcopy(ENDPOINT),
        extra={"remote_authority_v2": True},
    )


def _sent(log: list[str]) -> list[str]:
    return [entry for entry in log if entry in _SENT]


# -- per-caller outcome probes ----------------------------------------------


_LAUNCHED = object()


async def _spawn_outcome(
    outputs: tuple[Output, ...], monkeypatch: pytest.MonkeyPatch, *, expected: bool,
) -> str:
    async def fake_spawn(self: Any, child_argv: list[str], **kwargs: Any) -> object:
        return _LAUNCHED

    monkeypatch.setattr(CodeSpaceSpawner, "spawn", fake_spawn)
    transport = _FakeTransport(outputs)
    spawner = _spawner(transport)
    if expected:
        spawner.expect_record(_indexed())
    try:
        result: object = await spawner.spawn(["copilot"], session_id="s1")
    except RemoteSpawnCleanupPendingError:
        return "refuse"
    finally:
        transport.assert_read_only()
    assert result is _LAUNCHED
    return "launch"


async def _recover_outcome(outputs: tuple[Output, ...]) -> tuple[str, HostRecord | None]:
    transport = _FakeTransport(outputs)
    spawner = _spawner(transport)
    spawner.expect_record(_indexed())
    try:
        record = await spawner.recover_record("s1")
    except RemoteHostDeadError:
        return "dead", None
    except (ConnectionError, TimeoutError, asyncio.TimeoutError, RuntimeError, OSError):
        return "hold", None
    finally:
        transport.assert_read_only()
    return ("missing", None) if record is None else ("adopt", record)


def _classify_stop(result: bool | BaseException, log: list[str]) -> str:
    terminated = "terminate" in log
    if result is True:
        return "stopped" if terminated else "gone"
    return "unconfirmed" if terminated else "held"


async def _stop_outcome(
    outputs: tuple[Output, ...], monkeypatch: pytest.MonkeyPatch, entry: str,
) -> tuple[str, list[str]]:
    log: list[str] = []
    transport = _FakeTransport(outputs)
    _route_stops(monkeypatch, log)
    result: bool | BaseException
    try:
        if entry == "stop":
            result = await ssh_spawner_module.stop_mesh_host(
                cast(Any, transport), transport.ssh_config(), state_file=STATE,
                session_id="s1", nonce="n",
            )
        elif entry == "rollback":
            spawned = SimpleNamespace(state_file=STATE, nonce="n")
            result = await _spawner(transport).abort_spawned(cast(Any, spawned), "s1")
        else:
            monkeypatch.setattr(_TRANSPORT_FACTORY, lambda endpoint, **kw: transport)
            result = await stop_mesh_host_record(_indexed(), ENDPOINT)
    except (ConnectionError, RuntimeError, OSError) as exc:
        # Only the direct entries may raise; the record entry contains it.
        assert entry != "record"
        result = exc
    transport.assert_read_only()
    return _classify_stop(result, log), log


# -- the table, caller by caller --------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("expected", [False, True], ids=["fresh", "indexed"])
@pytest.mark.parametrize("row", ROWS, ids=_IDS)
async def test_spawn_follows_the_contract(
    row: Row, expected: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    want = row.spawn_expected if expected else row.spawn_fresh
    assert await _spawn_outcome(row.outputs, monkeypatch, expected=expected) == want


@pytest.mark.asyncio
@pytest.mark.parametrize("row", ROWS, ids=_IDS)
async def test_recover_record_follows_the_contract(row: Row) -> None:
    outcome, record = await _recover_outcome(row.outputs)

    assert outcome == row.recover
    if record is not None:
        assert (record.session_id, record.host_pid, record.child_pid) == ("s1", 100, 101)
        assert record.boundary == "ssh" and record.port == 0
        assert record.extra["remote_authority_v2"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["stop", "rollback", "record"])
@pytest.mark.parametrize("row", ROWS, ids=_IDS)
async def test_stop_follows_the_contract(
    row: Row, entry: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    outcome, log = await _stop_outcome(row.outputs, monkeypatch, entry)

    assert outcome == row.stop
    if row.stop in ("gone", "held"):
        # Nothing reaches the Host unless the first probe proved it live.
        assert _sent(log) == []


def _add_session(session_manager: Any) -> Any:
    from agent_bridge.session_manager import Session

    session = Session(
        "s1", "one", SpawnTarget(type="ssh", host="mesh-a", project="proj", cwd="/w"),
        "ssh:mesh-a",
    )
    session.acp_session_id = "acp-1"
    session_manager._sessions["s1"] = session
    return session


def _route_recovery(
    monkeypatch: pytest.MonkeyPatch, outputs: tuple[Output, ...],
) -> list[_FakeTransport]:
    transports: list[_FakeTransport] = []

    def build(endpoint: Any, **kwargs: Any) -> MeshSshSpawner:
        transports.append(_FakeTransport(outputs))
        return _spawner(transports[-1])

    monkeypatch.setattr(_SPAWNER_FACTORY, build)
    return transports


@pytest.mark.asyncio
@pytest.mark.parametrize("row", ROWS, ids=_IDS)
async def test_startup_recovery_follows_the_contract(
    row: Row, session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_session(session_manager)
    indexed = _indexed()
    session_manager._host_index.register(indexed)
    transports = _route_recovery(monkeypatch, row.outputs)

    await session_manager._recover_remote_host_records()

    assert len(transports) == 1
    transports[0].assert_read_only()
    current = session_manager._host_index.get("s1")
    inconclusive = "s1" in session_manager._remote_recovery_inconclusive
    if row.recover == "adopt":
        assert current is not None and current.boundary == "ssh"
        assert not inconclusive
    elif row.recover in ("dead", "missing"):
        assert current is None and not inconclusive
    else:
        assert current == indexed and inconclusive


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row", [row for row in ROWS if row.recover != "adopt"],
    ids=[row.id for row in ROWS if row.recover != "adopt"],
)
async def test_reattach_follows_the_contract(
    row: Row, session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_manager import RemoteHostRecoveryPendingError

    session = _add_session(session_manager)
    indexed = _indexed()
    session_manager._host_index.register(indexed)
    transports = _route_recovery(monkeypatch, row.outputs)

    if row.recover == "hold":
        with pytest.raises(RemoteHostRecoveryPendingError):
            await session_manager._try_reattach_live_host(session)
        assert session_manager._host_index.get("s1") == indexed
    else:
        assert await session_manager._try_reattach_live_host(session) is False
        assert session_manager._host_index.get("s1") is None
    for transport in transports:
        transport.assert_read_only()


@pytest.mark.asyncio
@pytest.mark.parametrize("row", ROWS, ids=_IDS)
async def test_reap_follows_the_contract(
    row: Row, session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import bridge_lock

    indexed = _indexed()
    session_manager._host_index.register(indexed)
    released: list[str] = []
    monkeypatch.setattr(bridge_lock, "remove_sync", released.append)
    log: list[str] = []
    transport = _FakeTransport(row.outputs)
    _route_stops(monkeypatch, log)
    monkeypatch.setattr(_TRANSPORT_FACTORY, lambda endpoint, **kw: transport)

    session_manager._reap_host_record(indexed, "session ended")
    # Retired only once the stop is confirmed, never synchronously.
    assert session_manager._host_index.get("s1") == indexed
    await asyncio.gather(*list(session_manager._remote_reap_tasks))

    transport.assert_read_only()
    assert _classify_stop(bool(released), log) == row.stop
    if row.stop in ("stopped", "gone"):
        assert session_manager._host_index.get("s1") is None
        assert released == ["s1"]
        assert "s1" not in session_manager._remote_recovery_inconclusive
    else:
        assert session_manager._host_index.get("s1") == indexed
        assert released == []
        assert "s1" in session_manager._remote_recovery_inconclusive
    if row.stop in ("gone", "held"):
        assert _sent(log) == []


# -- failures before any observation ----------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [ValueError("bad endpoint"), SshDestinationError("drift"), RuntimeError("x")],
)
async def test_startup_recovery_holds_when_the_spawner_cannot_be_built(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, error: Exception,
) -> None:
    _add_session(session_manager)
    indexed = _indexed()
    session_manager._host_index.register(indexed)

    def build(endpoint: Any, **kwargs: Any) -> MeshSshSpawner:
        raise error

    monkeypatch.setattr(_SPAWNER_FACTORY, build)

    await session_manager._recover_remote_host_records()

    assert session_manager._host_index.get("s1") == indexed
    assert "s1" in session_manager._remote_recovery_inconclusive


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [ValueError("bad endpoint"), SshDestinationError("drift"), RuntimeError("x")],
)
async def test_reap_holds_when_the_transport_cannot_be_built(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, error: Exception,
) -> None:
    from agent_bridge import bridge_lock

    indexed = _indexed()
    session_manager._host_index.register(indexed)
    released: list[str] = []
    monkeypatch.setattr(bridge_lock, "remove_sync", released.append)

    def build(endpoint: Any, **kwargs: Any) -> _FakeTransport:
        raise error

    monkeypatch.setattr(_TRANSPORT_FACTORY, build)

    session_manager._reap_host_record(indexed, "session ended")
    await asyncio.gather(*list(session_manager._remote_reap_tasks))

    assert session_manager._host_index.get("s1") == indexed
    assert released == []
    assert "s1" in session_manager._remote_recovery_inconclusive


# -- probe-output fuzz ------------------------------------------------------


_MISSING = object()
_WRONG_SHAPES: tuple[object, ...] = (_MISSING, None, True, 7, 1.5, "", [1], {"a": 1})
_AUTHORITY_FIELDS = (
    "version", "session_id", "pid", "host_pid", "child_pid", "port", "state", "nonce",
    "boot_id", "host_start_ticks", "child_start_ticks", "reverse_forwards",
    "protocol_version", "created_at", "host_version", "child_executable", "cwd",
)
_PATHS: tuple[tuple[str, ...], ...] = (
    ("marker",), ("authority",), ("record",), ("boot_id",), ("procs",),
    ("procs", "100"), ("procs", "100", "status"), ("procs", "100", "ticks"),
    ("procs", "101", "status"), ("procs", "101", "ticks"),
    *(("record", name) for name in _AUTHORITY_FIELDS),
)
_BASES: dict[str, Callable[[], dict[str, Any]]] = {
    "live": lambda: _probe(LIVE, record=_authority()),
    "dead": lambda: _probe(GONE, record=_authority()),
}


def _mutated(base: dict[str, Any], path: tuple[str, ...], value: object) -> str:
    data = copy.deepcopy(base)
    parent: Any = data
    for key in path[:-1]:
        parent = parent[key]
    if value is _MISSING:
        parent.pop(path[-1], None)
    else:
        parent[path[-1]] = value
    return json.dumps(data)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _PATHS, ids=[".".join(path) for path in _PATHS])
@pytest.mark.parametrize("base", list(_BASES))
async def test_wrong_shaped_probe_fields_never_weaken_the_contract(
    base: str, path: tuple[str, ...], monkeypatch: pytest.MonkeyPatch,
) -> None:
    for value in _WRONG_SHAPES:
        shape = "missing" if value is _MISSING else json.dumps(value)
        outputs: tuple[Output, ...] = (_mutated(_BASES[base](), path, value), EXITED)
        spawn = await _spawn_outcome(outputs, monkeypatch, expected=True)
        recover, _record = await _recover_outcome(outputs)
        stop, log = await _stop_outcome(outputs, monkeypatch, "record")
        case = f"{base} {'.'.join(path)}={shape}: spawn={spawn} recover={recover} stop={stop}"

        # Launch only over a Host recovery would also prune as dead, and a
        # stop that sends nothing succeeds only for that same dead Host.
        assert (spawn == "launch") == (recover in ("dead", "missing")), case
        assert stop != "gone" or recover == "dead", case
        if stop in ("stopped", "unconfirmed"):
            assert spawn == "refuse" and recover in ("adopt", "hold"), case
        else:
            assert _sent(log) == [], case
        if base == "live":
            # No shape of a live Host's reading may turn it into a dead one.
            assert recover in ("adopt", "hold") and stop != "gone", case
        else:
            assert recover in ("dead", "hold") and stop in ("gone", "held"), case
