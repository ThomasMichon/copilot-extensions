"""Mesh SSH Session Host spawner construction and restart-time recovery.

The transport, destination pinning and probe are covered by
``test_session_host_ssh_transport.py`` and ``test_session_host_ssh_probe.py``;
this file covers the spawner built on them and the startup recovery that
classifies indexed mesh Hosts from their endpoints alone.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, cast

import pytest
from ssh_manager import ConnectionManager, SSHConfig, SSHProfileResolutionError

from agent_bridge.session_host.endpoints import endpoint_from_ssh_config, forward_from_endpoint
from agent_bridge.session_host.host_index import HostRecord
from agent_bridge.session_host import ssh_transport as ssh_transport_module
from agent_bridge.session_host.spawner import (
    RemoteHostDeadError,
    RemoteSpawnCleanupPendingError,
)
from agent_bridge.session_host.ssh_destination import SshDestinationError, pinned_config
from agent_bridge.session_host.ssh_probe import PROBE_MARKER
from agent_bridge.session_host.ssh_spawner import (
    MeshSshSpawner,
    build_ssh_spawner,
    ssh_recovery_group_key,
    ssh_spawner_from_endpoint,
    stop_mesh_host_record,
)
from agent_bridge.session_host.ssh_remote_scripts import HOME_END_MARKER, identity_guard
from agent_bridge.session_host.ssh_transport import REMOTE_DIR_SUFFIX, MeshSshTransport
from agent_bridge.spawn_target import SpawnTarget

MACHINE_ID = "0123456789abcdef0123456789abcdef"
HOME_REPLY = (0, f"/home/u\n{MACHINE_ID}\n{HOME_END_MARKER}\n")
DESTINATION = {"hostname": "machine-a.example", "port": "22", "user": "u"}
_SPAWNER_FACTORY = "agent_bridge.session_host.ssh_spawner.ssh_spawner_from_endpoint"


_GUARD_PREFIX = "__agent_bridge_mid="


class _ScriptedManager:
    """ssh-manager double answering far-side commands by substring.

    A reply is ``(exit_code, stdout)`` or ``(exit_code, stdout, stderr)``.
    Every command after the home read carries the transport's identity guard
    (``identity_guard``) as its first line; the double records that line in
    ``guards`` and matches and records only the command it guards, so the
    guard's own ``$HOME`` never answers for the command.
    """

    def __init__(
        self, replies: dict[str, tuple[int, str] | tuple[int, str, str]] | None = None, *,
        connect_error: Exception | None = None,
    ) -> None:
        self.replies = dict(replies or {})
        self.connect_error = connect_error
        self.connected: list[tuple[str, Any]] = []
        self.commands: list[tuple[str, str, bytes | None]] = []
        self.guards: list[str] = []

    async def ensure_connected(self, name: str, source: Any, forwards: Any) -> None:
        self.connected.append((name, forwards))
        if self.connect_error is not None:
            raise self.connect_error

    async def exec_command(
        self, name: str, command: str, *, timeout: float = 60.0,
        input_bytes: bytes | None = None,
    ) -> SimpleNamespace:
        if command.startswith(_GUARD_PREFIX):
            guard, _newline, command = command.partition("\n")
            self.guards.append(guard)
        self.commands.append((name, command, input_bytes))
        for marker, reply in self.replies.items():
            if marker in command:
                stderr = reply[2] if len(reply) > 2 else ""
                return SimpleNamespace(exit_code=reply[0], stdout=reply[1], stderr=stderr)
        return SimpleNamespace(exit_code=0, stdout="", stderr="")


@pytest.fixture(autouse=True)
def profile(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The ``ssh -G`` view of every alias; tests edit it to retarget the alias.

    Like OpenSSH, an explicit port or user overrides the profile's choice. An
    ``"error"`` entry makes resolution fail.
    """
    current = dict(DESTINATION)

    class _Profile:
        def __init__(
            self, host_alias: str, user: str | None = None, port: int | None = None,
            config_file: str | None = None, **_options: Any,
        ) -> None:
            self.config = SSHConfig(
                host_alias=host_alias, user=user, port=port, config_file=config_file,
            )

        def get_ssh_config(self) -> SSHConfig:
            if current.get("error"):
                raise SSHProfileResolutionError(current["error"])
            values = dict(current)
            if self.config.port is not None:
                values["port"] = str(self.config.port)
            if self.config.user:
                values["user"] = self.config.user
            return SSHConfig(
                host_alias=self.config.host_alias, user=self.config.user,
                port=self.config.port, config_file=self.config.config_file,
                effective_config=tuple(values.items()),
            )

    monkeypatch.setattr("agent_bridge.session_host.ssh_transport.SSHProfileSource", _Profile)
    return current


def _manager(fake: object) -> ConnectionManager:
    return cast(ConnectionManager, fake)


def _transport(manager: object, **kwargs: Any) -> MeshSshTransport:
    return MeshSshTransport("mesh-a", manager=_manager(manager), **kwargs)


def _ssh_target(**overrides: Any) -> SpawnTarget:
    values: dict[str, Any] = {"type": "ssh", "host": "mesh-a", "project": "proj", "cwd": "/w"}
    values.update(overrides)
    return SpawnTarget(**values)


@pytest.mark.asyncio
async def test_build_spawner_uses_per_user_remote_dir() -> None:
    manager = _ScriptedManager({"$HOME": HOME_REPLY})
    transport = _transport(manager, user="u", reverse_forwards=["4100:127.0.0.1:4100"])

    spawner = await build_ssh_spawner(
        _ssh_target(), transport=transport, require_relay_ready=True,
    )

    assert spawner.boundary == "ssh"
    assert spawner.transport is transport
    assert spawner._remote_dir == f"/home/u/{REMOTE_DIR_SUFFIX}"
    assert spawner._require_relay_ready is True
    # Relay specs come from the transport only; the spawner concatenates both.
    assert spawner._reverse_forwards == []
    assert transport.endpoint_extra() == {
        "mesh_host": "mesh-a", "remote_dir": f"/home/u/{REMOTE_DIR_SUFFIX}",
        "ssh_destination": {**DESTINATION, "machine_id": MACHINE_ID},
    }
    # The endpoint helper below records exactly what a launch does.
    launched = endpoint_from_ssh_config(
        transport.ssh_config(), 4242, 5555, kind="ssh",
        reverse_forwards=transport.reverse_forwards(), extra=transport.endpoint_extra(),
    )
    assert launched == _endpoint()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "home_reply",
    [
        pytest.param((0, f"/home/u\n\n{HOME_END_MARKER}\n"), id="machine-id-unreadable"),
        pytest.param(
            (0, f"/home/u\nnot-a-machine-id\n{HOME_END_MARKER}\n"), id="machine-id-invalid",
        ),
    ],
)
async def test_build_spawner_refuses_a_far_side_without_a_machine_id(
    home_reply: tuple[int, str],
) -> None:
    manager = _ScriptedManager({"$HOME": home_reply})
    transport = _transport(manager, user="u")

    # Nothing is launched or recorded: an endpoint without a machine id could
    # not tell this machine from a replacement behind the same alias.
    with pytest.raises(RuntimeError, match="machine id"):
        await build_ssh_spawner(_ssh_target(), transport=transport)
    assert "ssh_destination" not in transport.endpoint_extra()
    assert all("$HOME" in command for _n, command, _i in manager.commands)


@pytest.mark.asyncio
async def test_build_spawner_refuses_windows_far_side() -> None:
    with pytest.raises(ValueError):
        await build_ssh_spawner(
            _ssh_target(ssh_shell="pwsh"), transport=_transport(_ScriptedManager()),
        )


def _endpoint(
    *, hostname: str = "machine-a.example", machine_id: str = MACHINE_ID,
    port: int | None = None, config_file: str | None = None,
) -> dict[str, Any]:
    """The endpoint a launch records (see test_build_spawner_uses_per_user_remote_dir)."""
    destination = {
        **DESTINATION, "hostname": hostname, "port": str(port or 22),
        "machine_id": machine_id,
    }
    config = pinned_config(
        SSHConfig(host_alias="mesh-a", user="u", port=port, config_file=config_file),
        destination,
    )
    remote_dir = f"/home/u/{REMOTE_DIR_SUFFIX}"
    return endpoint_from_ssh_config(
        config, 4242, 5555, kind="ssh", reverse_forwards=["4100:127.0.0.1:4100"],
        extra={"mesh_host": "mesh-a", "remote_dir": remote_dir, "ssh_destination": destination},
    )


def _record(
    endpoint: dict[str, Any], *, v2: bool = True, boundary: str = "ssh",
    session_id: str = "s1",
) -> HostRecord:
    return HostRecord(
        session_id=session_id, port=5555, host_pid=10, child_pid=11, nonce="n",
        boundary=boundary, endpoint=endpoint,
        extra={"remote_authority_v2": True} if v2 else {},
    )


def test_recovery_groups_distinguish_machines_behind_one_alias() -> None:
    base = _endpoint()
    keys = {
        ssh_recovery_group_key(_record(endpoint))
        for endpoint in (
            base, _endpoint(), _endpoint(port=2222), _endpoint(config_file="/cfg/b"),
            _endpoint(port=22), _endpoint(hostname="machine-b.example"),
            _endpoint(machine_id="f" * 32),
        )
    }

    assert len(keys) == 6
    assert ssh_recovery_group_key(_record(base)) in keys
    # An unset port (the profile's choice) and an explicit 22 normalize to the
    # same connection identity but may reach different machines.
    assert ssh_recovery_group_key(_record(base)) != ssh_recovery_group_key(
        _record(_endpoint(port=22))
    )


def test_recovery_group_survives_an_index_round_trip_and_skips_other_records() -> None:
    endpoint = json.loads(json.dumps(_endpoint()))

    assert ssh_recovery_group_key(_record(endpoint)) is not None
    assert ssh_recovery_group_key(_record(endpoint)) == ssh_recovery_group_key(
        _record(_endpoint())
    )
    with pytest.raises(ValueError, match="authority marker"):
        ssh_recovery_group_key(_record(endpoint, v2=False))
    assert ssh_recovery_group_key(_record(endpoint, boundary="codespace")) is None
    assert ssh_recovery_group_key(None) is None


def _authority(**overrides: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "version": 2, "session_id": "s1", "pid": 100, "host_pid": 100, "child_pid": 101,
        "port": 4242, "state": "running", "nonce": "n", "boot_id": "boot",
        "host_start_ticks": "1", "child_start_ticks": "2",
        "reverse_forwards": ["4100:127.0.0.1:4100"], "protocol_version": 1,
    }
    state.update(overrides)
    return state


def _probe(
    procs: dict[int, tuple[str, str]], *, authority: dict[str, Any] | None = None,
    boot_id: str = "boot",
) -> tuple[int, str]:
    return 0, json.dumps({
        "marker": PROBE_MARKER,
        "authority": "absent" if authority is None else "present",
        "record": authority,
        "boot_id": boot_id,
        "procs": {
            str(pid): {"status": status, "ticks": ticks}
            for pid, (status, ticks) in procs.items()
        },
    })


def _recovery_spawner(manager: object) -> MeshSshSpawner:
    return ssh_spawner_from_endpoint(_endpoint(), manager=_manager(manager))


@pytest.mark.asyncio
async def test_recover_record_rebuilds_live_ssh_host_from_endpoint() -> None:
    manager = _ScriptedManager({
        PROBE_MARKER: _probe(
            {100: ("present", "1"), 101: ("present", "2")}, authority=_authority(),
        ),
        "$HOME": HOME_REPLY,
    })

    record = await _recovery_spawner(manager).recover_record("s1")

    assert any(
        "/home/u/.agent-bridge/session-hosts/host-s1.json" in c
        for _n, c, _i in manager.commands
    )
    assert record is not None
    assert record.boundary == "ssh"
    assert (record.host_pid, record.child_pid) == (100, 101)
    assert record.endpoint["kind"] == "ssh"
    assert record.endpoint["remote_port"] == 4242
    assert record.endpoint["reverse_forwards"] == ["4100:127.0.0.1:4100"]
    assert record.endpoint["remote_dir"] == f"/home/u/{REMOTE_DIR_SUFFIX}"
    assert ssh_recovery_group_key(record) == ssh_recovery_group_key(_record(_endpoint()))
    # Only the home read runs unguarded; the probe re-checks the recorded
    # machine and home in the same remote invocation.
    assert "$HOME" in manager.commands[0][1]
    assert manager.guards == [identity_guard(MACHINE_ID, "/home/u")] * (len(manager.commands) - 1)
    assert len(manager.guards) >= 1


@pytest.mark.asyncio
async def test_recover_record_distinguishes_dead_from_unreachable() -> None:
    dead = _ScriptedManager({
        PROBE_MARKER: _probe(
            {100: ("absent", ""), 101: ("zombie", "2")}, authority=_authority(),
        ),
        "$HOME": HOME_REPLY,
    })
    with pytest.raises(RemoteHostDeadError):
        await _recovery_spawner(dead).recover_record("s1")

    # A reused PID (same boot, different start time) is not the Host, but
    # nothing proves the Host exited either: inconclusive, never dead.
    reused = _ScriptedManager({
        PROBE_MARKER: _probe(
            {100: ("present", "77"), 101: ("absent", "")}, authority=_authority(),
        ),
        "$HOME": HOME_REPLY,
    })
    with pytest.raises(ConnectionError) as reused_exc:
        await _recovery_spawner(reused).recover_record("s1")
    assert not isinstance(reused_exc.value, RemoteHostDeadError)

    unreachable = _ScriptedManager(connect_error=ConnectionError("no route"))
    with pytest.raises(ConnectionError) as excinfo:
        await _recovery_spawner(unreachable).recover_record("s1")
    assert not isinstance(excinfo.value, RemoteHostDeadError)

    # No authority: releasable only once the indexed PIDs are provably gone;
    # an unregistered session (no PIDs to check) stays inconclusive.
    missing = _ScriptedManager({
        PROBE_MARKER: _probe({10: ("absent", ""), 11: ("absent", "")}),
        "$HOME": HOME_REPLY,
    })
    unregistered = _recovery_spawner(missing)
    with pytest.raises(ConnectionError) as missing_exc:
        await unregistered.recover_record("s1")
    assert not isinstance(missing_exc.value, RemoteHostDeadError)
    registered = _recovery_spawner(missing)
    registered.expect_record(_record(_endpoint()))
    assert await registered.recover_record("s1") is None
    for manager in (dead, reused, missing):
        assert not any("kill" in command for _n, command, _i in manager.commands)


_LIVE = {100: ("present", "1"), 101: ("present", "2")}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "home_reply"),
    [
        pytest.param({"hostname": "machine-b.example"}, HOME_REPLY, id="alias-retargeted"),
        pytest.param({"port": "2222"}, HOME_REPLY, id="port-changed"),
        pytest.param({"hostname": "mesh-a"}, HOME_REPLY, id="host-block-removed"),
        pytest.param({"error": "bad config"}, HOME_REPLY, id="profile-unresolvable"),
        pytest.param({}, (0, f"/home/u\n{'f' * 32}\n{HOME_END_MARKER}\n"), id="machine-id-changed"),
        pytest.param({}, (0, f"/home/u\n\n{HOME_END_MARKER}\n"), id="machine-id-unreadable"),
        pytest.param({}, (0, f"/home/v\n{MACHINE_ID}\n{HOME_END_MARKER}\n"), id="home-changed"),
        pytest.param({}, (0, f"/home/u\n{MACHINE_ID}\n"), id="home-reply-truncated"),
        pytest.param({}, (1, ""), id="home-unreadable"),
    ],
)
async def test_recovery_never_inspects_a_machine_other_than_the_recorded_one(
    profile: dict[str, str], change: dict[str, str], home_reply: tuple[int, str],
) -> None:
    profile.update(change)  # the alias drifted between launch and restart
    manager = _ScriptedManager({
        PROBE_MARKER: _probe({}), "$HOME": home_reply,
    })
    spawner = _recovery_spawner(manager)
    spawner.expect_record(_record(_endpoint()))

    # The replacement machine has no authority and none of the PIDs, which
    # would read as "gone"; drift is inconclusive instead, so the record stays.
    with pytest.raises(SshDestinationError):
        await spawner.recover_record("s1")
    assert not any(PROBE_MARKER in command for _n, command, _i in manager.commands)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "destination",
    [
        pytest.param(None, id="missing"),
        pytest.param({"hostname": "machine-a.example", "user": "u"}, id="no-port"),
        pytest.param({**DESTINATION, "port": "x"}, id="bad-port"),
        pytest.param({**DESTINATION, "machine_id": "not-an-id"}, id="bad-machine-id"),
        pytest.param(DESTINATION, id="no-machine-id"),
        pytest.param({**DESTINATION, "machine_id": ""}, id="empty-machine-id"),
        pytest.param({**DESTINATION, "hostname": 7}, id="non-string"),
    ],
)
async def test_recovery_without_a_valid_recorded_destination_is_inconclusive(
    destination: Any,
) -> None:
    endpoint = _endpoint()
    if destination is None:
        endpoint.pop("ssh_destination")
    else:
        endpoint["ssh_destination"] = destination
    manager = _ScriptedManager({
        PROBE_MARKER: _probe(_LIVE, authority=_authority()), "$HOME": HOME_REPLY,
    })

    with pytest.raises(SshDestinationError):
        await ssh_spawner_from_endpoint(endpoint, manager=_manager(manager)).recover_record("s1")
    assert manager.connected == []


@pytest.mark.asyncio
async def test_rebuilt_transport_pins_the_recorded_destination(profile: dict[str, str]) -> None:
    manager = _ScriptedManager({
        PROBE_MARKER: _probe(_LIVE, authority=_authority()), "$HOME": HOME_REPLY,
    })
    profile["user"] = "someone-else"  # the endpoint's explicit user still wins

    record = await _recovery_spawner(manager).recover_record("s1")

    assert record is not None
    assert record.endpoint["ssh_destination"] == _endpoint()["ssh_destination"]
    assert forward_from_endpoint(record.endpoint)._config.extra_options == {
        "HostName": "machine-a.example", "Port": "22",
    }
    assert ssh_recovery_group_key(record) == ssh_recovery_group_key(_record(_endpoint()))


def test_recovery_spawner_requires_recorded_remote_dir() -> None:
    endpoint = _endpoint()
    endpoint.pop("remote_dir")

    with pytest.raises(ValueError):
        ssh_spawner_from_endpoint(endpoint, manager=_manager(_ScriptedManager()))
    with pytest.raises(ValueError, match="remote_dir"):
        ssh_recovery_group_key(_record(endpoint))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "kept", "inconclusive"),
    [
        (ConnectionError("unreachable"), True, True),
        (RemoteHostDeadError("dead"), False, False),
        (None, False, False),
    ],
)
async def test_startup_recovery_classifies_mesh_ssh_hosts(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, outcome: Any, kept: Any, inconclusive: Any,
) -> None:
    from agent_bridge.session_manager import Session

    session = Session("s1", "one", _ssh_target(), "ssh:mesh-a")
    session.acp_session_id = "acp-1"
    session_manager._sessions["s1"] = session
    session_manager._host_index.register(_record(_endpoint()))
    built = []
    expected: list[str] = []

    class FakeSpawner:
        boundary = "ssh"

        def expect_record(self, record: Any) -> None:
            expected.append(record.session_id)

        async def can_inspect_without_wake(self) -> Any:
            return True

        async def recover_record(self, session_id: Any) -> None:
            if outcome is not None:
                raise outcome
            return None

    def fake_build(endpoint: Any, **kwargs: Any) -> Any:
        built.append(endpoint["ssh"]["host_alias"])
        return FakeSpawner()

    monkeypatch.setattr(
        _SPAWNER_FACTORY,
        fake_build,
    )

    await session_manager._recover_remote_host_records()

    assert built == ["mesh-a"]
    assert expected == ["s1"]
    assert (session_manager._host_index.get("s1") is not None) is kept
    assert ("s1" in session_manager._remote_recovery_inconclusive) is inconclusive


@pytest.mark.asyncio
async def test_startup_recovery_inspects_each_machine_behind_one_alias(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_manager import Session

    inspected = {}
    for session_id, endpoint in (
        ("s1", _endpoint()), ("s2", _endpoint(port=2222)), ("s3", _endpoint(port=22)),
    ):
        session = Session(session_id, session_id, _ssh_target(), "ssh:mesh-a")
        session.acp_session_id = f"acp-{session_id}"
        session_manager._sessions[session_id] = session
        session_manager._host_index.register(_record(endpoint, session_id=session_id))

    class FakeSpawner:
        boundary = "ssh"

        def __init__(self, port: Any) -> None:
            self.port = port

        def expect_record(self, record: Any) -> None:
            pass

        async def can_inspect_without_wake(self) -> Any:
            return True

        async def recover_record(self, session_id: Any) -> None:
            inspected[session_id] = self.port
            raise RemoteHostDeadError("dead")

    monkeypatch.setattr(
        _SPAWNER_FACTORY,
        lambda endpoint, **_kwargs: FakeSpawner(endpoint["ssh"].get("port")),
    )

    await session_manager._recover_remote_host_records()

    # Each Host is classified through a spawner for its own machine, never
    # through the first record's spawner for the shared alias.
    assert inspected == {"s1": None, "s2": 2222, "s3": 22}


# -- malformed index records and late outcomes ------------------------------


def _ssh_field(name: str, value: Any) -> Any:
    def mutate(record: HostRecord) -> None:
        record.endpoint["ssh"][name] = value
    return mutate


def _endpoint_field(name: str, value: Any) -> Any:
    def mutate(record: HostRecord) -> None:
        record.endpoint[name] = value
    return mutate


def _drop_endpoint_field(name: str) -> Any:
    def mutate(record: HostRecord) -> None:
        record.endpoint.pop(name)
    return mutate


def _drop_ssh_field(name: str) -> Any:
    def mutate(record: HostRecord) -> None:
        record.endpoint["ssh"].pop(name)
    return mutate


def _record_field(name: str, value: Any) -> Any:
    def mutate(record: HostRecord) -> None:
        setattr(record, name, value)
    return mutate


_MALFORMED = {
    "port-text": _ssh_field("port", "invalid"),
    "port-list": _ssh_field("port", [22]),
    "port-object": _ssh_field("port", {"port": 22}),
    "port-bool": _ssh_field("port", True),
    "port-zero": _ssh_field("port", 0),
    "port-too-high": _ssh_field("port", 70000),
    "ssh-null": _endpoint_field("ssh", None),
    "ssh-text": _endpoint_field("ssh", "mesh-a"),
    "alias-missing": _drop_ssh_field("host_alias"),
    "alias-number": _ssh_field("host_alias", 7),
    "alias-empty": _ssh_field("host_alias", ""),
    "user-list": _ssh_field("user", ["u"]),
    "config-number": _ssh_field("config_file", 3),
    "options-list": _ssh_field("extra_options", ["a=b"]),
    "options-values": _ssh_field("extra_options", {"a": 1}),
    "remote-dir-missing": _drop_endpoint_field("remote_dir"),
    "remote-dir-number": _endpoint_field("remote_dir", 5),
    "remote-port-text": _endpoint_field("remote_port", "4242"),
    "remote-port-missing": _drop_endpoint_field("remote_port"),
    "local-port-negative": _endpoint_field("local_port", -1),
    "forwards-text": _endpoint_field("reverse_forwards", "4100:127.0.0.1:4100"),
    "forwards-numbers": _endpoint_field("reverse_forwards", [4100]),
    "mesh-host-number": _endpoint_field("mesh_host", 1),
    "endpoint-text": _record_field("endpoint", "ssh"),
    "endpoint-null": _record_field("endpoint", None),
    "endpoint-other-kind": _endpoint_field("kind", "codespace"),
    "extra-text": _record_field("extra", "v2"),
    "marker-missing": _record_field("extra", {}),
    "marker-truthy-text": _record_field("extra", {"remote_authority_v2": "yes"}),
    "host-pid-text": _record_field("host_pid", "100"),
    "child-pid-float": _record_field("child_pid", 1.5),
}


@pytest.mark.parametrize("mutate", list(_MALFORMED.values()), ids=list(_MALFORMED))
def test_malformed_mesh_records_are_rejected_not_skipped(mutate: Any) -> None:
    from agent_bridge.session_host.ssh_spawner import group_mesh_record

    record = _record(json.loads(json.dumps(_endpoint())))
    mutate(record)
    groups: dict[str, tuple[Any, list[tuple[Any, Any]]]] = {}

    with pytest.raises(ValueError):
        group_mesh_record(
            groups, SimpleNamespace(session_id="s1"), record,
            ready_timeout=1.0, unexpected_reap_seconds=1.0, active_reap_seconds=0.0,
        )
    assert groups == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("mutate", list(_MALFORMED.values()), ids=list(_MALFORMED))
async def test_startup_recovery_holds_a_malformed_mesh_record_and_recovers_others(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, mutate: Any,
) -> None:
    from agent_bridge.session_manager import Session

    for session_id in ("bad", "good"):
        session = Session(session_id, session_id, _ssh_target(), "ssh:mesh-a")
        session.acp_session_id = f"acp-{session_id}"
        session_manager._sessions[session_id] = session
    bad = _record(json.loads(json.dumps(_endpoint())), session_id="bad")
    mutate(bad)
    # The index loads persisted records without validating their fields.
    session_manager._host_index.register(bad)
    session_manager._host_index.register(
        _record(_endpoint(hostname="machine-b.example"), session_id="good"),
    )
    inspected: list[str] = []

    class FakeSpawner:
        boundary = "ssh"

        def __init__(self) -> None:
            self._expected: dict[str, tuple[int, int]] = {}

        def expect_record(self, record: Any) -> None:
            MeshSshSpawner.expect_record(cast(Any, self), record)

        async def can_inspect_without_wake(self) -> bool:
            return True

        async def recover_record(self, session_id: str) -> None:
            inspected.append(session_id)
            raise RemoteHostDeadError("dead")

    monkeypatch.setattr(_SPAWNER_FACTORY, lambda endpoint, **_kwargs: FakeSpawner())

    await session_manager._recover_remote_host_records()

    assert inspected == ["good"]
    assert session_manager._host_index.get("good") is None
    assert session_manager._host_index.get("bad") == bad
    assert "bad" in session_manager._remote_recovery_inconclusive
    assert "good" not in session_manager._remote_recovery_inconclusive


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["replaced", "retired"])
@pytest.mark.parametrize("outcome", ["dead", "missing", "unknown", "live"])
async def test_startup_recovery_ignores_late_outcomes_for_a_changed_record(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, change: str, outcome: str,
) -> None:
    from agent_bridge.session_manager import Session

    session = Session("s1", "one", _ssh_target(), "ssh:mesh-a")
    session.acp_session_id = "acp-1"
    session_manager._sessions["s1"] = session
    index = session_manager._host_index
    index.register(_record(_endpoint()))
    newer = _record(_endpoint())
    newer.nonce = "newer-launch"

    class FakeSpawner:
        boundary = "ssh"

        def expect_record(self, record: Any) -> None:
            pass

        async def can_inspect_without_wake(self) -> bool:
            return True

        async def recover_record(self, session_id: str) -> HostRecord | None:
            if change == "replaced":
                index.register(newer)
            else:
                index.remove(session_id)
            if outcome == "dead":
                raise RemoteHostDeadError("dead")
            if outcome == "unknown":
                raise ConnectionError("unreachable")
            return _record(_endpoint()) if outcome == "live" else None

    monkeypatch.setattr(_SPAWNER_FACTORY, lambda endpoint, **_kwargs: FakeSpawner())

    await session_manager._recover_remote_host_records()

    current = index.get("s1")
    if change == "replaced":
        assert current is not None and current.nonce == "newer-launch"
    else:
        assert current is None
    assert "s1" not in session_manager._remote_recovery_inconclusive
    assert "s1" not in session_manager._remote_recovery_skipped


@pytest.mark.asyncio
async def test_startup_recovery_timeout_does_not_hold_a_replaced_launch(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from agent_bridge.session_manager import Session

    session = Session("s1", "one", _ssh_target(), "ssh:mesh-a")
    session.acp_session_id = "acp-1"
    session_manager._sessions["s1"] = session
    index = session_manager._host_index
    index.register(_record(_endpoint()))
    newer = _record(_endpoint())
    newer.nonce = "newer-launch"

    class FakeSpawner:
        boundary = "ssh"

        def expect_record(self, record: Any) -> None:
            pass

        async def can_inspect_without_wake(self) -> bool:
            return True

        async def recover_record(self, session_id: str) -> None:
            index.register(newer)
            await asyncio.sleep(30)

    monkeypatch.setattr(_SPAWNER_FACTORY, lambda endpoint, **_kwargs: FakeSpawner())

    await session_manager._recover_remote_host_records(timeout_seconds=0.05)

    from agent_bridge.session_host.host_index import launch_identity

    assert launch_identity(index.get("s1")) == launch_identity(newer)
    assert "s1" not in session_manager._remote_recovery_inconclusive


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{"remote_authority_v2": True}, {}])
async def test_failed_startup_attach_never_prunes_a_mesh_record(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, extra: dict[str, Any],
) -> None:
    from unittest.mock import AsyncMock

    from agent_bridge.session_manager import Session

    session = Session("s1", "one", _ssh_target(), "ssh:mesh-a")
    session.acp_session_id = "acp-1"
    session_manager._sessions["s1"] = session
    record = _record(_endpoint())
    record.extra = extra
    session_manager._host_index.register(record)
    monkeypatch.setattr(
        session_manager, "_recover_remote_host_records", AsyncMock(return_value=0),
    )
    attach = AsyncMock(return_value=False)
    monkeypatch.setattr(session_manager, "_reattach_one", attach)

    assert await session_manager.reattach_session_hosts() == 0
    assert session_manager._host_index.get("s1") is not None
    assert attach.await_args is not None
    assert attach.await_args.kwargs["prune_on_fail"] is False


# ``exec_command`` returns an SSH failure as an ordinary result: exit 255, or a
# non-zero exit whose stderr names a dropped connection. Every consumer must
# read it as an inconclusive lost connection, never as the far side's answer.
_SECRET_STDERR = "client_loop: send disconnect: Broken pipe for u@machine-a.example"
_CONNECTION_LOST = [
    pytest.param((255, "", ""), id="ssh-exit-255"),
    pytest.param((1, "", _SECRET_STDERR), id="transient-stderr"),
]


def _lost(reply: tuple[int, str, str]) -> _ScriptedManager:
    return _ScriptedManager({"$HOME": HOME_REPLY, PROBE_MARKER: reply})


def _assert_lost(exc: BaseException) -> None:
    assert isinstance(exc, ConnectionError)
    assert not isinstance(exc, RemoteHostDeadError)
    assert "machine-a" not in str(exc) and "Broken pipe" not in str(exc)
    assert exc.__cause__ is None and exc.__context__ is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", _CONNECTION_LOST)
async def test_a_lost_connection_while_recovering_is_inconclusive(
    reply: tuple[int, str, str],
) -> None:
    for expect in (False, True):
        manager = _lost(reply)
        spawner = _recovery_spawner(manager)
        if expect:
            spawner.expect_record(_record(_endpoint()))
        with pytest.raises(ConnectionError) as excinfo:
            await spawner.recover_record("s1")
        _assert_lost(excinfo.value)
        assert sum(PROBE_MARKER in command for _n, command, _i in manager.commands) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", _CONNECTION_LOST)
async def test_a_lost_connection_while_inspecting_refuses_the_launch(
    reply: tuple[int, str, str],
) -> None:
    manager = _lost(reply)
    spawner = _recovery_spawner(manager)
    spawner.expect_record(_record(_endpoint()))

    with pytest.raises(RemoteSpawnCleanupPendingError) as excinfo:
        await spawner.spawn(["copilot"], session_id="s1")

    assert "machine-a" not in str(excinfo.value)
    assert excinfo.value.__cause__ is None and excinfo.value.__context__ is None
    # Nothing was copied or launched over the unresolved Host.
    assert all(payload is None for _n, _c, payload in manager.commands)
    assert not any("nohup" in command for _n, command, _i in manager.commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", _CONNECTION_LOST)
async def test_a_lost_connection_while_stopping_keeps_the_record(
    reply: tuple[int, str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _lost(reply)
    rebuild = ssh_transport_module.ssh_transport_from_endpoint
    monkeypatch.setattr(
        "agent_bridge.session_host.ssh_transport.ssh_transport_from_endpoint",
        lambda endpoint, **_kwargs: rebuild(endpoint, manager=_manager(manager)),
    )

    state = "/home/u/.agent-bridge/session-hosts/host-s1.json"
    record = SimpleNamespace(session_id="s1", state_file=state, nonce="n")

    assert await stop_mesh_host_record(record, _endpoint()) is False
    # One probe, no retry over the lost connection, nothing sent to the Host.
    assert sum(PROBE_MARKER in command for _n, command, _i in manager.commands) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", _CONNECTION_LOST)
async def test_a_lost_connection_ends_the_ready_poll_at_once(
    reply: tuple[int, str, str],
) -> None:
    state = "/home/u/.agent-bridge/session-hosts/host-s1.json"
    manager = _ScriptedManager({"$HOME": HOME_REPLY, state: reply})
    spawner = ssh_spawner_from_endpoint(_endpoint(), manager=_manager(manager), ready_timeout=30)

    with pytest.raises(ConnectionError) as excinfo:
        await asyncio.wait_for(
            spawner._poll_state(state, "unused.log", session_id="s1", nonce="n"), 5,
        )

    _assert_lost(excinfo.value)
    assert sum(state in command for _n, command, _i in manager.commands) == 1
