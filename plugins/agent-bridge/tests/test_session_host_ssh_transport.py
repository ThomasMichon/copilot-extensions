"""Far-side mesh SSH Session Host transport, spawner and recovery tests."""

from __future__ import annotations

import asyncio
import json
import shutil
import stat
from types import SimpleNamespace
from pathlib import Path
from typing import Any, cast

import pytest
from ssh_manager import ConnectionManager, SSHConfig

from agent_bridge.session_host.endpoints import (
    endpoint_from_ssh_config,
    forward_from_endpoint,
    ssh_config_from_endpoint,
)
from agent_bridge.session_host.host_index import HostRecord
from agent_bridge.session_host.spawner import CodeSpaceSpawner, RemoteHostDeadError
from agent_bridge.session_host.ssh_probe import PROBE_MARKER
from agent_bridge.session_host.ssh_transport import (
    REMOTE_DIR_SUFFIX,
    MeshSshTransport,
    build_ssh_spawner,
    far_side_ssh_supported,
    plan_ssh_auth_hooks,
    ssh_recovery_group_key,
    ssh_remote_child_argv,
    ssh_spawner_from_endpoint,
    ssh_transport_from_endpoint,
)
from agent_bridge.spawn_target import SpawnTarget

RELAY = "git-credential-relay"


class _ScriptedManager:
    """ssh-manager double answering far-side commands by substring."""

    def __init__(
        self, replies: dict[str, tuple[int, str]] | None = None, *,
        connect_error: Exception | None = None,
    ) -> None:
        self.replies = dict(replies or {})
        self.connect_error = connect_error
        self.connected: list[tuple[str, Any]] = []
        self.commands: list[tuple[str, str, bytes | None]] = []

    async def ensure_connected(self, name: str, source: Any, forwards: Any) -> None:
        self.connected.append((name, forwards))
        if self.connect_error is not None:
            raise self.connect_error

    async def exec_command(
        self, name: str, command: str, *, timeout: float = 60.0,
        input_bytes: bytes | None = None,
    ) -> SimpleNamespace:
        self.commands.append((name, command, input_bytes))
        for marker, reply in self.replies.items():
            if marker in command:
                return SimpleNamespace(exit_code=reply[0], stdout=reply[1], stderr="")
        return SimpleNamespace(exit_code=0, stdout="", stderr="")


class _LocalShellManager:
    """ssh-manager double that executes far-side commands with a local ``sh``."""

    async def ensure_connected(self, name: str, source: Any, forwards: Any) -> None:
        return None

    async def exec_command(
        self, name: str, command: str, *, timeout: float = 60.0,
        input_bytes: bytes | None = None,
    ) -> SimpleNamespace:
        proc = await asyncio.create_subprocess_exec(
            "sh", "-c", command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate(input_bytes)
        return SimpleNamespace(
            exit_code=proc.returncode, stdout=out.decode(), stderr=err.decode(),
        )


class _ResolvedSource:
    """Profile-source double whose ``ssh -G`` view resolves login user ``u``."""

    def get_ssh_config(self) -> SSHConfig:
        return SSHConfig(host_alias="mesh-a", effective_config=(("user", "u"),))


def _manager(fake: object) -> ConnectionManager:
    return cast(ConnectionManager, fake)


def _transport(manager: object, **kwargs: Any) -> MeshSshTransport:
    return MeshSshTransport(
        "mesh-a", manager=_manager(manager), source=_ResolvedSource(), **kwargs,
    )


def _ssh_target(**overrides: Any) -> SpawnTarget:
    values: dict[str, Any] = {"type": "ssh", "host": "mesh-a", "project": "proj", "cwd": "/w"}
    values.update(overrides)
    return SpawnTarget(**values)


@pytest.mark.asyncio
async def test_transport_uses_private_master_and_login_free_commands() -> None:
    manager = _ScriptedManager({'printf "%s" "$HOME"': (0, "/home/u")})
    transport = _transport(manager, reverse_forwards=["4100:127.0.0.1:4100"])

    assert await transport.home_dir() == "/home/u"
    assert await transport.home_dir() == "/home/u"
    assert await transport.path_exists("/home/u/b.pyz") is False
    await transport.run_script("echo hi")

    # A key distinct from the interactive alias key, never carrying forwards,
    # so the far-side transport cannot tear down the mesh launch's master.
    assert manager.connected
    identity = SSHConfig(host_alias="mesh-a").connection_identity
    key = f"session-host-ssh:mesh-a:{identity}:port=profile"
    assert all(entry == (key, []) for entry in manager.connected)
    home_commands = [c for _n, c, _i in manager.commands if "$HOME" in c]
    assert len(home_commands) == 1
    assert manager.commands[-1][1:] == ("sh -s", b"echo hi")
    assert transport.boundary == "ssh"
    assert transport.reverse_forwards() == ["4100:127.0.0.1:4100"]


@pytest.mark.asyncio
async def test_home_dir_rejects_non_absolute_home() -> None:
    transport = _transport(_ScriptedManager({"$HOME": (0, "relative")}))

    with pytest.raises(RuntimeError, match="remote home"):
        await transport.home_dir()


@pytest.mark.asyncio
async def test_endpoint_pins_the_resolved_login_user() -> None:
    transport = _transport(_ScriptedManager({"$HOME": (0, "/home/u")}))
    assert transport.ssh_config().user is None
    await transport.home_dir()

    endpoint = endpoint_from_ssh_config(transport.ssh_config(), 4321, 5555, kind="ssh")
    reap_cfg = ssh_config_from_endpoint(endpoint)

    # A restarted bridge reaches the same account the launch resolved, even
    # if the alias's configured user changes afterwards.
    assert reap_cfg.user == "u"
    assert reap_cfg.ssh_target == "u@mesh-a"


@pytest.mark.asyncio
async def test_transports_for_different_machines_never_share_a_master() -> None:
    manager = _ScriptedManager()
    first = MeshSshTransport("mesh-a", user="u", manager=_manager(manager), source=object())
    same = MeshSshTransport("mesh-a", user="u", manager=_manager(manager), source=object())
    other_port = MeshSshTransport(
        "mesh-a", user="u", port=2222, manager=_manager(manager), source=object(),
    )
    # An unset port lets the SSH profile pick (say 2222); an explicit 22
    # overrides it, so it can be another machine despite the same identity.
    explicit_22 = MeshSshTransport(
        "mesh-a", user="u", port=22, manager=_manager(manager), source=object(),
    )
    other_config = MeshSshTransport(
        "mesh-a", user="u", config_file="/cfg/b", manager=_manager(manager),
        source=object(),
    )

    for transport in (first, same, other_port, other_config, explicit_22):
        await transport.run("true")

    # ensure_connected replaces a master whose key is reused with another
    # connection identity, so overlapping transports for different machines
    # must not share a key; identical connections still share one master.
    keys = [name for name, _forwards in manager.connected]
    assert keys[0] == keys[1]
    assert len(set(keys)) == 4
    assert keys[4] != keys[0]


@pytest.mark.asyncio
async def test_unreachable_host_propagates_connection_error() -> None:
    transport = _transport(_ScriptedManager(connect_error=ConnectionError("down")))

    with pytest.raises(ConnectionError):
        await transport.run("true")


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX shell")
async def test_push_file_installs_private_file_atomically(tmp_path: Path) -> None:
    payload = tmp_path / "bundle.pyz"
    payload.write_bytes(b"bundle-bytes")
    dest = tmp_path / "remote" / "session-host" / "bundle.pyz"
    transport = _transport(_LocalShellManager())

    await transport.push_file(str(payload), str(dest))
    await transport.push_file(str(payload), str(dest))

    assert dest.read_bytes() == b"bundle-bytes"
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert stat.S_IMODE(dest.parent.stat().st_mode) == 0o700
    assert [p.name for p in dest.parent.iterdir()] == ["bundle.pyz"]
    assert await transport.path_exists(str(dest)) is True


@pytest.mark.asyncio
async def test_push_file_failure_raises() -> None:
    transport = _transport(_ScriptedManager({"cat >": (1, "")}))

    with pytest.raises(RuntimeError, match="bundle copy"):
        await transport.push_file(__file__, "/home/u/x")


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, True),
        ({"ssh_shell": "bash"}, True),
        ({"ssh_shell": "sh"}, True),
        ({"ssh_shell": "zsh"}, True),
        ({"auth_hooks": [{"name": RELAY, "local_port": 4100}]}, True),
        ({"ssh_shell": "pwsh"}, False),
        ({"ssh_shell": "powershell"}, False),
        ({"ssh_shell": "cmd"}, False),
        ({"ssh_shell": "fish"}, False),
        ({"elevated": True}, False),
        ({"host": None}, False),
        ({"type": "command"}, False),
        ({"auth_hooks": [{"name": "other", "local_port": 5000}]}, False),
    ],
)
def test_far_side_support_predicate(overrides: Any, expected: Any) -> None:
    assert far_side_ssh_supported(_ssh_target(**overrides)) is expected


def test_child_argv_uses_target_login_shell() -> None:
    assert ssh_remote_child_argv("exec x", _ssh_target(ssh_shell="zsh")) == [
        "zsh", "-lc", "exec x",
    ]
    with pytest.raises(ValueError):
        ssh_remote_child_argv("x", _ssh_target(ssh_shell="pwsh"))


def test_auth_plan_maps_relay_to_supervised_specs() -> None:
    hooks: list[dict[str, Any]] = [
        {"name": RELAY, "local_port": 4100, "remote_port": 4100,
         "env": {"LC_GIT_CREDENTIAL_RELAY": "4100"}},
        {"name": "other", "local_port": 5000, "env": {"X": "1"}},
        {"name": RELAY, "local_port": 4200, "remote_port": 4200},
        {"name": "env-only", "env": {"Y": "2"}},
    ]

    plan = plan_ssh_auth_hooks(hooks, port_alive=lambda port: port == 4100)

    assert plan.reverse_forwards == ("4100:127.0.0.1:4100",)
    assert plan.dead_ports == (4200,)
    assert plan.unsupported_hooks == ("other",)
    assert plan.env == {"LC_GIT_CREDENTIAL_RELAY": "4100", "X": "1", "Y": "2"}


@pytest.mark.asyncio
async def test_build_spawner_uses_per_user_remote_dir() -> None:
    manager = _ScriptedManager({"$HOME": (0, "/home/u")})
    transport = _transport(manager, reverse_forwards=["4100:127.0.0.1:4100"])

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
    }


@pytest.mark.asyncio
async def test_build_spawner_refuses_windows_far_side() -> None:
    with pytest.raises(ValueError):
        await build_ssh_spawner(
            _ssh_target(ssh_shell="pwsh"), transport=_transport(_ScriptedManager()),
        )


def _endpoint(**connection: Any) -> dict[str, Any]:
    # A launch pins the resolved login user (home_dir) before recording.
    transport = _transport(
        _ScriptedManager(), user="u", reverse_forwards=["4100:127.0.0.1:4100"],
        **connection,
    )
    transport.remote_dir = f"/home/u/{REMOTE_DIR_SUFFIX}"
    return endpoint_from_ssh_config(
        transport.ssh_config(), 4242, 5555, kind="ssh",
        reverse_forwards=transport.reverse_forwards(),
        extra=transport.endpoint_extra(),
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


def _group(endpoint: dict[str, Any]) -> str:
    port = endpoint["ssh"].get("port")
    return (
        f"ssh:{ssh_config_from_endpoint(endpoint).connection_identity}:"
        f"port={'profile' if port is None else port}:{endpoint['remote_dir']}"
    )


def test_recovery_groups_distinguish_machines_behind_one_alias() -> None:
    base = _endpoint()
    keys = {
        ssh_recovery_group_key(_record(endpoint))
        for endpoint in (
            base, _endpoint(), _endpoint(port=2222), _endpoint(config_file="/cfg/b"),
            _endpoint(port=22),
        )
    }

    assert len(keys) == 4
    assert ssh_recovery_group_key(_record(base)) in keys
    # An unset port (the profile's choice) and an explicit 22 normalize to the
    # same connection identity but may reach different machines.
    assert ssh_recovery_group_key(_record(base)) != ssh_recovery_group_key(
        _record(_endpoint(port=22))
    )


def test_endpoint_round_trip_rebuilds_transport_forward_and_group() -> None:
    endpoint = json.loads(json.dumps(_endpoint()))

    rebuilt = ssh_transport_from_endpoint(endpoint, manager=_manager(_ScriptedManager()))
    forward = forward_from_endpoint(endpoint)

    assert rebuilt.host_alias == "mesh-a"
    assert rebuilt.reverse_forwards() == ["4100:127.0.0.1:4100"]
    assert rebuilt.remote_dir == f"/home/u/{REMOTE_DIR_SUFFIX}"
    assert forward._config.host_alias == "mesh-a"
    assert (forward._remote_port, forward.local_port) == (4242, 5555)
    assert ssh_recovery_group_key(_record(endpoint)) == _group(endpoint)
    assert ssh_recovery_group_key(_record(endpoint, v2=False)) is None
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


def _recovery_spawner(manager: object) -> CodeSpaceSpawner:
    return ssh_spawner_from_endpoint(_endpoint(), manager=_manager(manager))


@pytest.mark.asyncio
async def test_recover_record_rebuilds_live_ssh_host_from_endpoint() -> None:
    manager = _ScriptedManager({
        PROBE_MARKER: _probe(
            {100: ("present", "1"), 101: ("present", "2")}, authority=_authority(),
        ),
        "$HOME": (0, "/home/u"),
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
    assert ssh_recovery_group_key(record) == _group(_endpoint())


@pytest.mark.asyncio
async def test_recover_record_distinguishes_dead_from_unreachable() -> None:
    dead = _ScriptedManager({
        PROBE_MARKER: _probe(
            {100: ("absent", ""), 101: ("zombie", "2")}, authority=_authority(),
        ),
        "$HOME": (0, "/home/u"),
    })
    with pytest.raises(RemoteHostDeadError):
        await _recovery_spawner(dead).recover_record("s1")

    # A reused PID (same boot, different start time) is not the Host, but
    # nothing proves the Host exited either: inconclusive, never dead.
    reused = _ScriptedManager({
        PROBE_MARKER: _probe(
            {100: ("present", "77"), 101: ("absent", "")}, authority=_authority(),
        ),
        "$HOME": (0, "/home/u"),
    })
    with pytest.raises(ConnectionError) as reused_exc:
        await _recovery_spawner(reused).recover_record("s1")
    assert not isinstance(reused_exc.value, RemoteHostDeadError)

    unreachable = _ScriptedManager(connect_error=ConnectionError("no route"))
    with pytest.raises(ConnectionError) as excinfo:
        await _recovery_spawner(unreachable).recover_record("s1")
    assert not isinstance(excinfo.value, RemoteHostDeadError)

    missing = _ScriptedManager({PROBE_MARKER: _probe({}), "$HOME": (0, "/home/u")})
    assert await _recovery_spawner(missing).recover_record("s1") is None
    for manager in (dead, reused, missing):
        assert not any("kill" in command for _n, command, _i in manager.commands)


def test_recovery_spawner_requires_recorded_remote_dir() -> None:
    endpoint = _endpoint()
    endpoint.pop("remote_dir")

    with pytest.raises(ValueError):
        ssh_spawner_from_endpoint(endpoint, manager=_manager(_ScriptedManager()))
    assert ssh_recovery_group_key(_record(endpoint)) is None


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
        "agent_bridge.session_host.ssh_transport.ssh_spawner_from_endpoint",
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
        "agent_bridge.session_host.ssh_transport.ssh_spawner_from_endpoint",
        lambda endpoint, **_kwargs: FakeSpawner(endpoint["ssh"].get("port")),
    )

    await session_manager._recover_remote_host_records()

    # Each Host is classified through a spawner for its own machine, never
    # through the first record's spawner for the shared alias.
    assert inspected == {"s1": None, "s2": 2222, "s3": 22}
