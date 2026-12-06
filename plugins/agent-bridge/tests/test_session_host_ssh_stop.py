"""No-signal lifecycle of far-side mesh SSH Session Hosts.

Covers Host-owned stop, launch refusal over an unresolved Host, recovery
classification and record retirement. None of these paths may ever send a
signal to, or delete a file on, the far side. The probe itself is covered in
``test_session_host_ssh_probe.py``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from ssh_manager import SSHConfig

from agent_bridge.session_host import ssh_spawner as ssh_spawner_module
from agent_bridge.session_host.deferred_cleanup import DeferredCleanup
from agent_bridge.session_host.spawner import (
    CodeSpaceSpawner,
    RemoteHostDeadError,
    RemoteSpawnCleanupPendingError,
)
from agent_bridge.session_host.ssh_probe import (
    PROBE_MARKER,
)
from agent_bridge.session_host.ssh_spawner import (
    MeshSshSpawner,
    stop_mesh_host,
    stop_mesh_host_record,
)

STATE = "/home/u/.agent-bridge/session-hosts/host-s1.json"


def _mesh_endpoint(remote_port: int) -> dict[str, Any]:
    """A well-formed recorded mesh endpoint (destination and pins included)."""
    return {
        "kind": "ssh", "remote_port": remote_port, "local_port": 0,
        "remote_dir": "/home/u/.cache/agent-bridge/session-host",
        "ssh_destination": {
            "hostname": "machine-a.example", "port": "22", "user": "u",
            "machine_id": "0123456789abcdef0123456789abcdef",
        },
        "ssh": {
            "host_alias": "mesh-a", "user": "u",
            "extra_options": {"HostName": "machine-a.example", "Port": "22"},
        },
    }
_FORBIDDEN = ("kill", "unlink", "remove(", "rm ")

def _authority(**overrides: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "version": 2, "session_id": "s1", "pid": 100, "host_pid": 100, "child_pid": 101,
        "port": 4242, "state": "running", "nonce": "n", "boot_id": "boot",
        "host_start_ticks": "1", "child_start_ticks": "2",
        "reverse_forwards": [], "protocol_version": 1,
    }
    state.update(overrides)
    return state


def _probe_output(
    procs: dict[int, tuple[str, str]], *, authority: Any = None,
    status: str | None = None, boot_id: str = "boot",
) -> str:
    return json.dumps({
        "marker": PROBE_MARKER,
        "authority": status or ("absent" if authority is None else "present"),
        "record": authority,
        "boot_id": boot_id,
        "procs": {
            str(pid): {"status": state, "ticks": ticks}
            for pid, (state, ticks) in procs.items()
        },
    })


LIVE = {100: ("present", "1"), 101: ("present", "2")}
GONE = {100: ("absent", ""), 101: ("zombie", "2")}


class _FakeTransport:
    """Far-side double answering each probe from a scripted sequence."""

    boundary = "ssh"

    def __init__(self, *outputs: str | Exception) -> None:
        self.outputs = list(outputs)
        self.commands: list[str] = []

    async def run(self, command: str, *, timeout: float = 60.0) -> tuple[int, str, str]:
        self.commands.append(command)
        output = self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]
        if isinstance(output, Exception):
            raise output
        return 0, output, ""

    async def home_dir(self) -> str:
        return "/home/u"

    def ssh_config(self) -> SSHConfig:
        return SSHConfig(host_alias="mesh-a", user="u")

    def endpoint_extra(self) -> dict[str, Any]:
        return {"remote_dir": "/home/u/.cache/agent-bridge/session-host"}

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
    def __init__(self, log: list[str], *, busy: bool) -> None:
        self.log = log
        self.busy = busy

    async def attach(self, last_acked: int = 0, *, nonce: bytes = b"") -> None:
        self.log.append(f"attach:{nonce.decode()}")
        if self.busy:
            raise ConnectionError("another front is still attached")

    async def terminate(self) -> None:
        self.log.append("terminate")

    async def frames(self) -> AsyncIterator[Any]:
        frames: tuple[Any, ...] = ()
        for frame in frames:
            yield frame

    async def close(self) -> None:
        self.log.append("close")


def _factories(log: list[str], *, busy_attempts: int = 0) -> dict[str, Any]:
    attempts = {"n": 0}

    async def client(port: int) -> _FakeClient:
        attempts["n"] += 1
        return _FakeClient(log, busy=attempts["n"] <= busy_attempts)

    return {
        "forward_factory": lambda config, port: _FakeForward(log),
        "client_factory": client,
    }


async def _stop(transport: _FakeTransport, log: list[str], **kwargs: Any) -> bool:
    options: dict[str, Any] = {"nonce": "n", "timeout": 5.0, **_factories(log)}
    options.update(kwargs)
    return await stop_mesh_host(
        transport, transport.ssh_config(), state_file=STATE, session_id="s1", **options,
    )


@pytest.fixture(autouse=True)
def _fast_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ssh_spawner_module, "_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(ssh_spawner_module, "_PROBE_TIMEOUT_FLOOR", 0.01)


def _raw_probe(**fields: Any) -> str:
    data: dict[str, Any] = {
        "marker": PROBE_MARKER, "authority": "absent", "record": None,
        "boot_id": "boot", "procs": {},
    }
    data.update(fields)
    return json.dumps(data)


_ABSENT = {"status": "absent", "ticks": ""}


# -- strict probe output on the recovery and stop paths -------------------


@pytest.mark.asyncio
async def test_a_corrupt_pid_key_never_classifies_a_host_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corrupt = _raw_probe(
        authority="present", record=_authority(), procs={"100": _ABSENT, "1O1": _ABSENT},
    )
    with pytest.raises(ConnectionError) as excinfo:
        await _spawner(_FakeTransport(corrupt)).recover_record("s1")
    assert not isinstance(excinfo.value, RemoteHostDeadError)

    missing = _spawner(_FakeTransport(_probe_output({}), _raw_probe(procs={"1O1": _ABSENT})))
    missing.expect_record(SimpleNamespace(session_id="s1", host_pid=100, child_pid=101))
    with pytest.raises(ConnectionError):
        await missing.recover_record("s1")

    transport = _FakeTransport(corrupt)
    monkeypatch.setattr(
        "agent_bridge.session_host.ssh_transport.ssh_transport_from_endpoint",
        lambda endpoint: transport,
    )
    record = SimpleNamespace(session_id="s1", state_file=STATE, nonce="n")
    endpoint = _mesh_endpoint(4242)
    assert not await stop_mesh_host_record(record, endpoint)
    # The endpoint is valid, so the corrupt output was actually probed.
    assert transport.commands
    transport.assert_read_only()


# -- Host-owned stop -------------------------------------------------------


@pytest.mark.asyncio
async def test_stop_asks_the_host_to_terminate_then_verifies_exit() -> None:
    transport = _FakeTransport(
        _probe_output(LIVE, authority=_authority()),
        _probe_output(LIVE),
        _probe_output(GONE),
    )
    log: list[str] = []

    # The bridge's own front may still be attached for the first attempt.
    assert await _stop(transport, log, **_factories(log, busy_attempts=1))

    assert log.count("terminate") == 1
    assert "attach:n" in log
    assert log[-1] == "cancel"
    transport.assert_read_only()


@pytest.mark.asyncio
async def test_stop_accepts_a_reboot_or_an_already_dead_host() -> None:
    rebooted = _FakeTransport(
        _probe_output(LIVE, authority=_authority()),
        _probe_output(LIVE, boot_id="new-boot"),
    )
    assert await _stop(rebooted, [])

    log: list[str] = []
    dead = _FakeTransport(_probe_output(GONE, authority=_authority()))
    assert await _stop(dead, log)
    assert log == []
    for transport in (rebooted, dead):
        transport.assert_read_only()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("authority", "status", "nonce"),
    [
        (None, None, "n"),
        (_authority(nonce="other-launch"), None, "n"),
        (_authority(session_id="s2"), None, "n"),
        (None, "malformed", "n"),
        (_authority(), None, ""),
    ],
)
async def test_stop_refuses_an_authority_for_another_launch(
    authority: Any, status: str | None, nonce: str,
) -> None:
    transport = _FakeTransport(_probe_output(LIVE, authority=authority, status=status))
    log: list[str] = []

    assert not await _stop(transport, log, nonce=nonce)

    assert "terminate" not in log
    transport.assert_read_only()


@pytest.mark.asyncio
async def test_stop_is_inconclusive_when_a_process_survives() -> None:
    # The Host exits but its child does not: never signalled, never "dead".
    transport = _FakeTransport(
        _probe_output(LIVE, authority=_authority()),
        _probe_output({100: ("absent", ""), 101: ("present", "2")}),
    )
    log: list[str] = []

    assert not await _stop(transport, log, timeout=0.2)

    assert log.count("terminate") == 1
    transport.assert_read_only()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("procs", "boot_id", "state"),
    [
        pytest.param(LIVE, "", "running", id="missing-boot-id"),
        pytest.param({100: ("present", "9"), 101: ("present", "2")}, "boot", "running",
                     id="host-ticks-mismatch"),
        pytest.param({100: ("present", "1"), 101: ("present", "9")}, "boot", "running",
                     id="child-ticks-mismatch"),
        pytest.param({100: ("absent", ""), 101: ("present", "2")}, "boot", "running",
                     id="lone-child-survivor"),
        pytest.param({100: ("present", "1"), 101: ("absent", "")}, "boot", "running",
                     id="child-gone-before-published"),
        pytest.param({100: ("unreadable", ""), 101: ("present", "2")}, "boot", "running",
                     id="host-unreadable"),
        pytest.param({100: ("present", "9"), 101: ("absent", "")}, "boot", "child_exited",
                     id="exited-child-host-mismatch"),
    ],
)
async def test_stop_sends_nothing_when_the_first_probe_is_inconclusive(
    procs: dict[int, tuple[str, str]], boot_id: str, state: str,
) -> None:
    transport = _FakeTransport(
        _probe_output(procs, authority=_authority(state=state), boot_id=boot_id),
        _probe_output(GONE),
    )
    log: list[str] = []

    assert not await _stop(transport, log)

    # No forward was opened, no attach or TERMINATE sent, and only one probe ran.
    assert log == []
    assert len(transport.commands) == 1
    transport.assert_read_only()


class _StallingTransport(_FakeTransport):
    """Answers scripted probes, except that probe ``stall_at`` never answers."""

    def __init__(self, *outputs: str, stall_at: int) -> None:
        super().__init__(*outputs)
        self.stall_at = stall_at
        self.timeouts: list[float] = []

    async def run(self, command: str, *, timeout: float = 60.0) -> tuple[int, str, str]:
        self.timeouts.append(timeout)
        if len(self.timeouts) - 1 == self.stall_at:
            self.commands.append(command)
            await asyncio.Event().wait()
        return await super().run(command, timeout=timeout)


@pytest.mark.asyncio
@pytest.mark.parametrize("stall_at", [0, 1])
async def test_stop_ends_inconclusive_within_its_budget_when_a_probe_stalls(
    stall_at: int,
) -> None:
    transport = _StallingTransport(
        _probe_output(LIVE, authority=_authority()), _probe_output(GONE), stall_at=stall_at,
    )
    log: list[str] = []
    loop = asyncio.get_running_loop()
    started = loop.time()

    stopped = await asyncio.wait_for(_stop(transport, log, timeout=1.0), 5.0)

    assert stopped is False
    assert loop.time() - started < 1.5
    assert all(0 < timeout <= 1.0 for timeout in transport.timeouts)
    assert log.count("terminate") == stall_at
    transport.assert_read_only()


@pytest.mark.asyncio
async def test_stop_caps_each_probe_below_a_long_stop_budget() -> None:
    transport = _StallingTransport(
        _probe_output(LIVE, authority=_authority()), _probe_output(GONE), stall_at=-1,
    )

    assert await _stop(transport, [], timeout=60.0)

    assert max(transport.timeouts) <= ssh_spawner_module._PROBE_TIMEOUT_CAP


@pytest.mark.asyncio
async def test_stop_treats_a_reused_pid_as_exited_only_by_start_time() -> None:
    transport = _FakeTransport(
        _probe_output({100: ("present", "1"), 101: ("absent", "")},
                      authority=_authority(state="child_exited")),
        _probe_output({100: ("present", "5"), 101: ("absent", "")}),
    )

    assert await _stop(transport, [])


@pytest.mark.asyncio
async def test_stop_ignores_a_reused_pid_of_an_already_reaped_child() -> None:
    # child_exited is published only after the Host waited on its child; an
    # unrelated long-lived process now at that PID must not wedge the stop.
    reused = {100: ("present", "1"), 101: ("present", "9")}
    transport = _FakeTransport(
        _probe_output(reused, authority=_authority(state="child_exited")),
        _probe_output({100: ("absent", ""), 101: ("present", "9")}),
    )
    log: list[str] = []

    assert await _stop(transport, log)

    assert log.count("terminate") == 1
    transport.assert_read_only()


@pytest.mark.asyncio
async def test_stop_record_reports_unreachable_as_inconclusive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _FakeTransport(ConnectionError("no route to host"))
    monkeypatch.setattr(
        "agent_bridge.session_host.ssh_transport.ssh_transport_from_endpoint",
        lambda endpoint: transport,
    )
    record = SimpleNamespace(session_id="s1", state_file=STATE, nonce="n")
    endpoint = _mesh_endpoint(4100)

    assert not await stop_mesh_host_record(record, endpoint)
    assert transport.commands


# -- launch guard and recovery ---------------------------------------------


def _spawner(transport: _FakeTransport) -> MeshSshSpawner:
    return MeshSshSpawner(transport, remote_dir="/home/u/.cache/agent-bridge/session-host")


class _BundleTransport:
    """Records the bundle cache's verify/push calls."""

    def __init__(self, cached: bool | BaseException, pushed: BaseException | None = None) -> None:
        self.cached = cached
        self.pushed = pushed
        self.calls: list[str] = []

    async def verify_file(self, local_path: str, remote_path: str) -> bool:
        self.calls.append(f"verify {local_path} {remote_path}")
        if isinstance(self.cached, BaseException):
            raise self.cached
        return self.cached

    async def push_file(self, local_path: str, remote_path: str) -> None:
        self.calls.append(f"push {local_path} {remote_path}")
        if self.pushed is not None:
            raise self.pushed

    async def path_exists(self, remote_path: str) -> bool:
        raise AssertionError("a mesh bundle is never trusted by existence alone")


_BUNDLE = "/home/u/.cache/agent-bridge/session-host/session-host-abc.pyz"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cached", "pushed"),
    [
        pytest.param(True, False, id="identical-cache-reused"),
        # A truncated or altered file under the bundle's content-hash name
        # (an interrupted earlier copy) is replaced, never launched.
        pytest.param(False, True, id="corrupt-or-missing-cache-replaced"),
    ],
)
async def test_mesh_bundle_cache_is_verified_before_reuse(cached: bool, pushed: bool) -> None:
    transport = _BundleTransport(cached)

    await _spawner(cast(Any, transport))._ensure_bundle("bundle.pyz", _BUNDLE)

    expected = [f"verify bundle.pyz {_BUNDLE}"]
    if pushed:
        expected.append(f"push bundle.pyz {_BUNDLE}")
    assert transport.calls == expected


@pytest.mark.asyncio
async def test_unverifiable_mesh_bundle_cache_is_never_reused_or_replaced() -> None:
    from agent_bridge.session_host.ssh_destination import SshTransportError

    transport = _BundleTransport(SshTransportError("mesh SSH bundle check failed"))

    with pytest.raises(SshTransportError):
        await _spawner(cast(Any, transport))._ensure_bundle("bundle.pyz", _BUNDLE)

    assert transport.calls == [f"verify bundle.pyz {_BUNDLE}"]


@pytest.mark.asyncio
async def test_directory_at_mesh_bundle_path_fails_the_launch() -> None:
    # The far side reports a directory (or anything non-regular) at the bundle
    # path as a mismatch, and the install refuses to rename into it; the
    # spawner surfaces that value-free failure instead of reusing the path.
    from agent_bridge.session_host.ssh_transport import SshRemoteError

    refusal = SshRemoteError("mesh SSH copy refused a directory or symlink destination")
    transport = _BundleTransport(False, pushed=refusal)

    with pytest.raises(SshRemoteError) as raised:
        await _spawner(cast(Any, transport))._ensure_bundle("bundle.pyz", _BUNDLE)

    assert raised.value is refusal
    assert _BUNDLE not in str(raised.value)
    assert transport.calls == [f"verify bundle.pyz {_BUNDLE}", f"push bundle.pyz {_BUNDLE}"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output", "allowed"),
    [
        (_probe_output({}), True),
        (_probe_output(GONE, authority=_authority()), True),
        (_probe_output(LIVE, authority=_authority()), False),
        (_probe_output({100: ("present", "9"), 101: ("absent", "")},
                       authority=_authority()), False),
        (_probe_output({}, status="malformed"), False),
        (_probe_output({}, status="unreadable"), False),
        (_probe_output(LIVE, authority=_authority(), boot_id=""), False),
    ],
)
async def test_spawn_refuses_to_replace_an_unresolved_host(
    monkeypatch: pytest.MonkeyPatch, output: str, allowed: bool,
) -> None:
    launched: list[str] = []

    async def fake_spawn(self: Any, child_argv: list[str], **kwargs: Any) -> str:
        launched.append(kwargs["session_id"])
        return "spawned"

    monkeypatch.setattr(CodeSpaceSpawner, "spawn", fake_spawn)
    transport = _FakeTransport(output)

    if allowed:
        spawned: object = await _spawner(transport).spawn(["copilot"], session_id="s1")
        assert spawned == "spawned"
    else:
        with pytest.raises(RemoteSpawnCleanupPendingError):
            await _spawner(transport).spawn(["copilot"], session_id="s1")
    assert launched == (["s1"] if allowed else [])
    assert STATE in transport.commands[0]
    transport.assert_read_only()


class _DriftedTransport(_FakeTransport):
    async def home_dir(self) -> str:
        from agent_bridge.session_host.ssh_destination import SshDestinationError

        raise SshDestinationError("the alias now resolves to another machine")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transport",
    [
        pytest.param(_FakeTransport(ConnectionError("no route to host")), id="unreachable"),
        pytest.param(_FakeTransport(asyncio.TimeoutError()), id="timeout"),
        pytest.param(_FakeTransport("not json"), id="malformed-output"),
        pytest.param(_FakeTransport(json.dumps({"marker": "other"})), id="foreign-output"),
        pytest.param(_DriftedTransport(_probe_output({})), id="destination-drift"),
    ],
)
async def test_spawn_treats_an_uninspectable_earlier_host_as_pending_cleanup(
    monkeypatch: pytest.MonkeyPatch, transport: _FakeTransport,
) -> None:
    launched: list[str] = []

    async def fake_spawn(self: Any, child_argv: list[str], **kwargs: Any) -> str:
        launched.append(kwargs["session_id"])
        return "spawned"

    monkeypatch.setattr(CodeSpaceSpawner, "spawn", fake_spawn)

    # Callers keep ownership and do not retry on this error (unlike an
    # ordinary launch failure), so an unknown earlier state must raise it.
    with pytest.raises(RemoteSpawnCleanupPendingError):
        await _spawner(transport).spawn(["copilot"], session_id="s1")
    assert launched == []
    transport.assert_read_only()


@pytest.mark.asyncio
async def test_recover_record_never_releases_a_host_it_cannot_prove_gone() -> None:
    inconclusive = (
        _probe_output({100: ("unreadable", ""), 101: ("present", "2")}, authority=_authority()),
        _probe_output(LIVE, authority=_authority(), boot_id=""),
        _probe_output({}, status="malformed"),
    )
    for output in inconclusive:
        transport = _FakeTransport(output)
        with pytest.raises(ConnectionError) as excinfo:
            await _spawner(transport).recover_record("s1")
        assert not isinstance(excinfo.value, RemoteHostDeadError)
        transport.assert_read_only()

    rebooted = _FakeTransport(_probe_output(LIVE, authority=_authority(), boot_id="new"))
    with pytest.raises(RemoteHostDeadError):
        await _spawner(rebooted).recover_record("s1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"reverse_forwards": "4100:127.0.0.1:4100"},
        {"reverse_forwards": ["4100:0.0.0.0:4100"]},
        {"reverse_forwards": ["70000:127.0.0.1:4100"]},
        {"reverse_forwards": [4100]},
        {"protocol_version": "1"},
        {"protocol_version": True},
        {"created_at": "yesterday"},
        {"created_at": float("nan")},
        {"host_version": 3},
        {"cwd": ["/w"]},
    ],
)
async def test_recover_record_rejects_fields_the_launcher_never_writes(
    overrides: dict[str, Any],
) -> None:
    transport = _FakeTransport(_probe_output(LIVE, authority=_authority(**overrides)))

    with pytest.raises(ConnectionError) as excinfo:
        await _spawner(transport).recover_record("s1")

    assert not isinstance(excinfo.value, RemoteHostDeadError)


@pytest.mark.asyncio
async def test_recover_record_keeps_well_formed_optional_fields() -> None:
    authority = _authority(
        reverse_forwards=["4100:127.0.0.1:4100"], created_at=1_700_000_000,
        host_version="1.2", cwd="/w",
    )

    record = await _spawner(
        _FakeTransport(_probe_output(LIVE, authority=authority)),
    ).recover_record("s1")

    assert record is not None
    assert record.created_at == 1_700_000_000.0
    assert record.endpoint["reverse_forwards"] == ["4100:127.0.0.1:4100"]
    assert record.extra["cwd"] == "/w"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expected_pids", "procs", "missing"),
    [
        # Without indexed PIDs (an unregistered session) a missing authority
        # proves nothing: a launch can stop before publishing one.
        (None, {}, False),
        ((100, 101), GONE, True),
        ((100, 101), {100: ("present", "1"), 101: ("absent", "")}, False),
        ((100, 101), {100: ("unreadable", ""), 101: ("absent", "")}, False),
        ((0, 0), {}, False),
    ],
)
async def test_missing_authority_is_missing_only_once_indexed_pids_are_gone(
    expected_pids: tuple[int, int] | None, procs: dict[int, tuple[str, str]], missing: bool,
) -> None:
    transport = _FakeTransport(_probe_output({}), _probe_output(procs))
    spawner = _spawner(transport)
    if expected_pids is not None:
        spawner.expect_record(SimpleNamespace(
            session_id="s1", host_pid=expected_pids[0], child_pid=expected_pids[1],
        ))

    if missing:
        assert await spawner.recover_record("s1") is None
    else:
        with pytest.raises(ConnectionError) as excinfo:
            await spawner.recover_record("s1")
        assert not isinstance(excinfo.value, RemoteHostDeadError)
    transport.assert_read_only()


@pytest.mark.asyncio
async def test_failed_launch_cleanup_stops_only_its_own_launch() -> None:
    transport = _FakeTransport(_probe_output(LIVE, authority=_authority(nonce="other")))

    assert not await _spawner(transport)._abort_remote_launch(
        STATE, "s1", expected_nonce="n",
    )
    transport.assert_read_only()


# -- session manager wiring ------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False])
async def test_remote_reap_leaves_ownership_to_the_admitted_retirement(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, confirmed: bool,
) -> None:
    """A confirmed stop alone must not release session-keyed locks a newer launch may hold."""
    stops: list[str] = []
    released: list[str] = []

    async def fake_stop(record: Any, endpoint: Any) -> bool:
        stops.append(record.session_id)
        return confirmed

    monkeypatch.setattr(ssh_spawner_module, "stop_mesh_host_record", fake_stop)
    for name in ("_release_container_lock", "_release_unprotected_codespace_lock"):
        monkeypatch.setattr(
            session_manager, name, lambda sid, _n=name: released.append(_n),
        )
    record = SimpleNamespace(
        session_id="s1", boundary="ssh", host_pid=100, child_pid=101,
        state_file=STATE, nonce="n",
    )

    assert await session_manager._remote_reap(record, {"kind": "ssh"}) is confirmed

    assert stops == ["s1"]
    assert released == []


def _indexed_mesh_record(
    session_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, list[str]]:
    from agent_bridge import bridge_lock
    from agent_bridge.session_host.host_index import HostIndex, HostRecord

    session_manager._host_index = HostIndex(tmp_path / "hosts.json")
    record = HostRecord(
        session_id="s1", port=4242, host_pid=100, child_pid=101, state_file=STATE,
        nonce="n", boundary="ssh", endpoint={"kind": "ssh", "port": 4242},
    )
    session_manager._host_index.register(record)
    released: list[str] = []
    monkeypatch.setattr(bridge_lock, "remove_sync", released.append)
    return record, released


async def _settle_reaps(session_manager: Any) -> None:
    await asyncio.gather(*list(session_manager._remote_reap_tasks))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param(True, id="confirmed"),
        pytest.param(False, id="inconclusive"),
        pytest.param(ConnectionError("no route to host"), id="unreachable"),
    ],
)
async def test_mesh_record_and_lock_are_retired_only_after_a_confirmed_stop(
    session_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    outcome: bool | Exception,
) -> None:
    record, released = _indexed_mesh_record(session_manager, tmp_path, monkeypatch)

    async def fake_stop(rec: Any, endpoint: Any) -> bool:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(ssh_spawner_module, "stop_mesh_host_record", fake_stop)

    session_manager._reap_host_record(record, "session ended")
    assert session_manager._host_index.get("s1") == record
    await _settle_reaps(session_manager)

    if outcome is True:
        assert session_manager._host_index.get("s1") is None
        assert released == ["s1"]
        assert "s1" not in session_manager._remote_recovery_inconclusive
    else:
        assert session_manager._host_index.get("s1") == record
        assert released == []
        assert "s1" in session_manager._remote_recovery_inconclusive


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["confirmed", "inconclusive", "error"])
async def test_a_stop_outcome_never_touches_a_newer_launch(
    session_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    import dataclasses

    record, released = _indexed_mesh_record(session_manager, tmp_path, monkeypatch)
    newer = dataclasses.replace(record, host_pid=200, child_pid=201, nonce="m")

    async def fake_stop(rec: Any, endpoint: Any) -> bool:
        session_manager._host_index.register(newer)
        if outcome == "error":
            raise ConnectionError("unreachable")
        return outcome == "confirmed"

    monkeypatch.setattr(ssh_spawner_module, "stop_mesh_host_record", fake_stop)

    session_manager._reap_host_record(record, "session ended")
    await _settle_reaps(session_manager)

    assert session_manager._host_index.get("s1") == newer
    assert released == []
    # The old launch's late outcome must not hold back the healthy replacement.
    assert "s1" not in session_manager._remote_recovery_inconclusive


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["inconclusive", "error"])
async def test_a_late_failed_stop_of_a_retired_record_marks_nothing(
    session_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    record, released = _indexed_mesh_record(session_manager, tmp_path, monkeypatch)

    async def fake_stop(rec: Any, endpoint: Any) -> bool:
        session_manager._host_index.remove("s1")
        if outcome == "error":
            raise ConnectionError("unreachable")
        return False

    monkeypatch.setattr(ssh_spawner_module, "stop_mesh_host_record", fake_stop)

    session_manager._reap_host_record(record, "session ended")
    await _settle_reaps(session_manager)

    assert session_manager._host_index.get("s1") is None
    assert released == []
    assert "s1" not in session_manager._remote_recovery_inconclusive


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["inconclusive", "error"])
async def test_a_failed_stop_of_the_current_launch_holds_it(
    session_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    record, released = _indexed_mesh_record(session_manager, tmp_path, monkeypatch)

    async def fake_stop(rec: Any, endpoint: Any) -> bool:
        if outcome == "error":
            raise ConnectionError("unreachable")
        return False

    monkeypatch.setattr(ssh_spawner_module, "stop_mesh_host_record", fake_stop)

    session_manager._reap_host_record(record, "session ended")
    await _settle_reaps(session_manager)

    assert session_manager._host_index.get("s1") == record
    assert released == []
    assert "s1" in session_manager._remote_recovery_inconclusive


@pytest.mark.asyncio
async def test_an_exited_mesh_child_leaves_the_record_to_the_confirmed_stop(
    session_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_status import SessionStatus

    record, released = _indexed_mesh_record(session_manager, tmp_path, monkeypatch)

    async def unreachable(rec: Any, endpoint: Any) -> bool:
        return False

    monkeypatch.setattr(ssh_spawner_module, "stop_mesh_host_record", unreachable)

    class _Client:
        host_child_exit_code = 0

        async def shutdown(self) -> None:
            return None

    client = _Client()
    session = SimpleNamespace(
        session_id="s1", _lifecycle_lock=asyncio.Lock(), client=client,
        status=SessionStatus.IDLE, event_log=None,
    )
    session_manager._sessions["s1"] = session

    await session_manager._settle_exited_host_client(session, record, client)
    await _settle_reaps(session_manager)

    assert session.status is SessionStatus.STOPPED
    # The child exited, but the Host itself is only known gone once a stop is
    # confirmed; until then its record keeps the target owned.
    assert session_manager._host_index.get("s1") == record
    assert released == []
    assert "s1" in session_manager._remote_recovery_inconclusive


# -- far-side output never reaches errors or logs --------------------------

_SECRET = "/home/secret-user"
_MACHINE = "0123456789abcdef0123456789abcdef"


class _EchoingTransport(_FakeTransport):
    """Every command fails and prints far-side identity on both streams."""

    async def run(self, command: str, *, timeout: float = 60.0) -> tuple[int, str, str]:
        self.commands.append(command)
        return 3, f"{_SECRET}\n{_MACHINE}\n", f"error in {_SECRET}"


def test_mesh_launch_failures_report_only_rc_and_stderr_presence() -> None:
    detail = _spawner(_FakeTransport(""))._remote_failure_detail(
        3, f"{_SECRET}\n{_MACHINE}", f"error in {_SECRET}",
    )

    assert detail == "(rc=3, stderr present)"
    assert "rc=3" in CodeSpaceSpawner(cast(Any, _FakeTransport("")))._remote_failure_detail(3, "", "boom")


@pytest.mark.asyncio
async def test_an_unready_mesh_launch_never_reads_or_echoes_the_host_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    transport = _EchoingTransport("")
    spawner = MeshSshSpawner(
        transport, remote_dir=f"{_SECRET}/.cache/agent-bridge/session-host", ready_timeout=0,
    )

    with pytest.raises(TimeoutError) as exc_info:
        await spawner._poll_state(
            f"{_SECRET}/state.json", f"{_SECRET}/host.log", session_id="s1", nonce="n",
        )

    assert _SECRET not in str(exc_info.value)
    assert _MACHINE not in str(exc_info.value)
    assert not any("tail" in command for command in transport.commands)
    assert _SECRET not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [ConnectionError(f"ssh to {_SECRET} failed"), ValueError(f"bad {_MACHINE}")],
)
async def test_mesh_stop_failures_log_only_the_error_type(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: Exception,
) -> None:
    def broken(endpoint: Any) -> Any:
        raise failure

    monkeypatch.setattr(
        "agent_bridge.session_host.ssh_transport.ssh_transport_from_endpoint", broken,
    )
    record = SimpleNamespace(session_id="s1", state_file=STATE, nonce="n")
    endpoint = _mesh_endpoint(4100)

    with caplog.at_level("WARNING"):
        assert not await stop_mesh_host_record(record, endpoint)

    assert type(failure).__name__ in caplog.text
    assert _SECRET not in caplog.text
    assert _MACHINE not in caplog.text


# -- launch and inspection failures are value-free, unchained and bounded --

_LEAK = "u@10.9.8.7:2222 Permission denied (publickey) /home/secret-user"


def _assert_value_free(error: BaseException) -> None:
    import traceback

    assert error.__cause__ is None
    assert error.__context__ is None
    rendered = "".join(traceback.format_exception(error))
    for text in (str(error), repr(error), rendered):
        assert "secret-user" not in text
        assert "10.9.8.7" not in text
        assert "publickey" not in text


_DRIFT = "the SSH destination no longer matches the recorded one (changed: hostname)"


class _SecretDriftTransport(_FakeTransport):
    async def home_dir(self) -> str:
        from agent_bridge.session_host.ssh_destination import SshDestinationError

        try:
            raise ConnectionError(_LEAK)
        except ConnectionError:
            raise SshDestinationError(_DRIFT) from None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transport",
    [
        pytest.param(_FakeTransport(ConnectionError(_LEAK)), id="manager-error"),
        pytest.param(_FakeTransport(FileNotFoundError(2, _LEAK)), id="missing-ssh"),
        pytest.param(_FakeTransport(OSError(_LEAK)), id="os-error"),
        pytest.param(_FakeTransport(RuntimeError(_LEAK)), id="runtime-error"),
        pytest.param(_FakeTransport(TimeoutError(_LEAK)), id="timeout"),
        pytest.param(_SecretDriftTransport(_probe_output({})), id="drift"),
    ],
)
async def test_an_uninspectable_earlier_host_refusal_carries_no_far_side_values(
    monkeypatch: pytest.MonkeyPatch, transport: _FakeTransport,
) -> None:
    async def fake_spawn(self: Any, child_argv: list[str], **kwargs: Any) -> str:
        raise AssertionError("must not launch")

    monkeypatch.setattr(CodeSpaceSpawner, "spawn", fake_spawn)

    with pytest.raises(RemoteSpawnCleanupPendingError) as spawn_error:
        await _spawner(transport).spawn(["copilot"], session_id="s1")
    with pytest.raises(ConnectionError) as recover_error:
        await _spawner(transport).recover_record("s1")

    assert not isinstance(recover_error.value, RemoteHostDeadError)
    _assert_value_free(spawn_error.value)
    _assert_value_free(recover_error.value)
    if isinstance(transport, _SecretDriftTransport):
        # Drift stays distinguishable, with the destination module's own
        # field-naming message.
        assert str(recover_error.value) == _DRIFT


@pytest.mark.asyncio
async def test_one_deadline_bounds_the_whole_prelaunch_inspection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each probe answers within its own timeout, but together they outlive
    # the single inspection deadline.
    class _SlowTransport(_FakeTransport):
        async def run(self, command: str, *, timeout: float = 60.0) -> tuple[int, str, str]:
            await asyncio.sleep(0.15)
            return await super().run(command, timeout=timeout)

    monkeypatch.setattr(ssh_spawner_module, "INSPECT_TIMEOUT", 0.2)
    loop = asyncio.get_running_loop()
    for call in ("spawn", "recover"):
        spawner = _spawner(_SlowTransport(_probe_output({}), _probe_output(GONE)))
        spawner.expect_record(SimpleNamespace(session_id="s1", host_pid=100, child_pid=101))
        started = loop.time()
        error: BaseException
        if call == "spawn":
            with pytest.raises(RemoteSpawnCleanupPendingError) as refused:
                await spawner.spawn(["copilot"], session_id="s1")
            error = refused.value
        else:
            with pytest.raises(ConnectionError) as inconclusive:
                await spawner.recover_record("s1")
            error = inconclusive.value
            assert "timed out" in str(error)
        assert loop.time() - started < 1.0
        _assert_value_free(error)


@pytest.mark.asyncio
async def test_a_cancelled_prelaunch_inspection_stays_cancelled() -> None:
    transport = _StallingTransport(_probe_output({}), stall_at=0)
    task = asyncio.create_task(_spawner(transport).spawn(["copilot"], session_id="s1"))
    await asyncio.sleep(0.05)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raised", "expected_type", "kept"),
    [
        pytest.param(ConnectionError(_LEAK), ConnectionError, False, id="forward-error"),
        pytest.param(OSError(_LEAK), ConnectionError, False, id="os-error"),
        pytest.param(asyncio.TimeoutError(), TimeoutError, False, id="bare-timeout"),
        pytest.param(ValueError(_LEAK), RuntimeError, False, id="unexpected"),
        pytest.param(
            RuntimeError("remote Session Host launch failed (rc=3, stderr present)"),
            RuntimeError, True, id="bridge-launch-message",
        ),
        pytest.param(
            TimeoutError("remote Session Host did not report ready within 5s"),
            TimeoutError, True, id="bridge-ready-message",
        ),
    ],
)
async def test_a_failed_launch_is_value_free_and_unchained(
    monkeypatch: pytest.MonkeyPatch,
    raised: Exception, expected_type: type[Exception], kept: bool,
) -> None:
    async def fake_spawn(self: Any, child_argv: list[str], **kwargs: Any) -> str:
        try:
            raise ConnectionError(_LEAK)
        except ConnectionError:
            raise raised from None

    monkeypatch.setattr(CodeSpaceSpawner, "spawn", fake_spawn)

    with pytest.raises(Exception) as excinfo:
        await _spawner(_FakeTransport(_probe_output({}))).spawn(["copilot"], session_id="s1")

    assert type(excinfo.value) is expected_type
    assert (str(excinfo.value) == str(raised)) is kept
    _assert_value_free(excinfo.value)


@pytest.mark.asyncio
async def test_a_retained_launch_keeps_its_refusal_type_without_the_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_host.endpoints import CredentialRelayReadinessError

    for refusal in (
        RemoteSpawnCleanupPendingError(
            "remote Session Host launch failed and cleanup is inconclusive for s1; "
            "retaining target ownership"
        ),
        CredentialRelayReadinessError("credential relay readiness probe failed for remote loopback port 4100"),
    ):
        async def fake_spawn(
            self: Any, child_argv: list[str], _refusal: Exception = refusal, **kwargs: Any,
        ) -> str:
            raise _refusal from ConnectionError(_LEAK)

        monkeypatch.setattr(CodeSpaceSpawner, "spawn", fake_spawn)
        with pytest.raises(type(refusal)) as excinfo:
            await _spawner(_FakeTransport(_probe_output({}))).spawn(["copilot"], session_id="s1")
        assert str(excinfo.value) == str(refusal)
        _assert_value_free(excinfo.value)


def _ready(**overrides: Any) -> str:
    state: dict[str, Any] = {
        "session_id": "s1", "nonce": "n", "port": 4242, "pid": 100, "child_pid": 101,
        "protocol_version": 1,
    }
    state.update(overrides)
    return json.dumps(state)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "partial",
    [
        "[]", "null", '"text"', "{", _ready(port=True), _ready(port="4242"), _ready(port=0),
        _ready(port=70000), _ready(pid=True), _ready(pid="100"), _ready(child_pid=None),
        _ready(child_pid=-1), _ready(protocol_version="1"), _ready(protocol_version=True),
        _ready(protocol_version=0), _ready(session_id="s2"), _ready(nonce=["n"]),
        _ready(nonce="other"),
    ],
)
async def test_the_ready_poll_waits_through_partial_or_corrupt_state(partial: str) -> None:
    ready = f"  {_ready()}\n"
    spawner = MeshSshSpawner(
        _FakeTransport(partial, ready), remote_dir="/home/u/.cache/agent-bridge/session-host",
        ready_timeout=5,
    )

    state = await spawner._poll_state(STATE, "unused.log", session_id="s1", nonce="n")
    assert state["port"] == 4242

    stuck = MeshSshSpawner(
        _FakeTransport(partial), remote_dir="/home/u/.cache/agent-bridge/session-host",
        ready_timeout=0.1,
    )
    with pytest.raises(TimeoutError, match="did not report ready"):
        await stuck._poll_state(STATE, "unused.log", session_id="s1", nonce="n")


@pytest.mark.asyncio
async def test_a_stalled_state_read_never_outlives_the_ready_deadline() -> None:
    transport = _StallingTransport(_ready(), stall_at=0)
    spawner = MeshSshSpawner(
        transport, remote_dir="/home/u/.cache/agent-bridge/session-host", ready_timeout=0.3,
    )
    loop = asyncio.get_running_loop()
    started = loop.time()

    with pytest.raises(TimeoutError, match="did not report ready"):
        await spawner._poll_state(STATE, "unused.log", session_id="s1", nonce="n")

    assert loop.time() - started < 1.0
    assert all(timeout <= 0.3 for timeout in transport.timeouts)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        ValueError("bad frame"),
        asyncio.IncompleteReadError(b"", 4),
        RuntimeError("client closed"),
    ],
)
async def test_a_failed_terminate_attempt_still_ends_in_the_read_only_verdict(
    failure: Exception,
) -> None:
    log: list[str] = []

    class _BrokenClient(_FakeClient):
        async def attach(self, last_acked: int = 0, *, nonce: bytes = b"") -> None:
            log.append("attach")
            raise failure

    async def client(port: int) -> _FakeClient:
        return _BrokenClient(log, busy=False)

    survivor = _FakeTransport(
        _probe_output(LIVE, authority=_authority()), _probe_output(LIVE),
    )
    assert not await _stop(survivor, log, timeout=0.3, client_factory=client)
    assert "attach" in log
    assert "terminate" not in log
    survivor.assert_read_only()

    exited = _FakeTransport(_probe_output(LIVE, authority=_authority()), _probe_output(GONE))
    assert await _stop(exited, [], client_factory=client)


async def _slow_reap(seconds: float, done: asyncio.Event) -> None:
    """Cleanup that cancellation cannot shorten, like ssh-manager's shielded
    kill-and-reap of an ``ssh`` child."""
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while (left := end - loop.time()) > 0:
        try:
            await asyncio.sleep(left)
        except asyncio.CancelledError:
            continue
    done.set()


class _SlowCleanupTransport(_StallingTransport):
    """Probe ``stall_at`` never answers, and unwinding it takes ``reap`` seconds."""

    def __init__(self, *outputs: str, stall_at: int, reap: float) -> None:
        super().__init__(*outputs, stall_at=stall_at)
        self.reap = reap
        self.reaped = asyncio.Event()

    async def run(self, command: str, *, timeout: float = 60.0) -> tuple[int, str, str]:
        try:
            return await super().run(command, timeout=timeout)
        except asyncio.CancelledError:
            await _slow_reap(self.reap, self.reaped)
            raise


class _SlowForward(_FakeForward):
    def __init__(self, log: list[str], reap: float) -> None:
        super().__init__(log)
        self.reap = reap
        self.reaped = asyncio.Event()

    async def cancel(self) -> None:
        self.log.append("cancel")
        await _slow_reap(self.reap, self.reaped)


@pytest.mark.asyncio
@pytest.mark.parametrize("stall_at", [0, 1])
async def test_slow_probe_cleanup_never_delays_the_stop_verdict(stall_at: int) -> None:
    transport = _SlowCleanupTransport(
        _probe_output(LIVE, authority=_authority()), _probe_output(GONE),
        stall_at=stall_at, reap=1.5,
    )
    tracker = DeferredCleanup()
    loop = asyncio.get_running_loop()
    started = loop.time()

    stopped = await asyncio.wait_for(
        _stop(transport, [], timeout=0.4, cleanup=tracker), 5.0,
    )

    assert stopped is False
    # The budget plus the forward-teardown floor, not the 1.5 s reap.
    assert loop.time() - started < 0.4 + ssh_spawner_module._CLOSE_FLOOR + 0.4
    assert tracker.pending >= 1
    assert not transport.reaped.is_set()
    # The abandoned cleanup was never dropped: closing the owner finishes it.
    await tracker.aclose(5.0)
    assert transport.reaped.is_set()
    assert tracker.pending == 0
    transport.assert_read_only()


@pytest.mark.asyncio
async def test_slow_forward_teardown_never_delays_the_stop_verdict() -> None:
    # TERMINATE is accepted but the Host never exits, so the stop ends at its
    # budget and must then tear down the forward it opened.
    transport = _FakeTransport(_probe_output(LIVE, authority=_authority()), _probe_output(LIVE))
    log: list[str] = []
    forward = _SlowForward(log, reap=1.5)
    tracker = DeferredCleanup()
    loop = asyncio.get_running_loop()
    started = loop.time()

    stopped = await asyncio.wait_for(
        _stop(
            transport, log, timeout=0.4, cleanup=tracker,
            forward_factory=lambda config, port: forward,
        ),
        5.0,
    )

    assert stopped is False
    assert log.count("terminate") == 1 and "cancel" in log
    assert loop.time() - started < 0.4 + ssh_spawner_module._CLOSE_FLOOR + 0.4
    assert tracker.pending >= 1
    await tracker.aclose(5.0)
    assert forward.reaped.is_set()
    transport.assert_read_only()


@pytest.mark.asyncio
async def test_slow_state_read_cleanup_never_outlives_the_ready_deadline() -> None:
    transport = _SlowCleanupTransport(_ready(), stall_at=0, reap=1.5)
    spawner = MeshSshSpawner(
        transport, remote_dir="/home/u/.cache/agent-bridge/session-host", ready_timeout=0.3,
    )
    loop = asyncio.get_running_loop()
    started = loop.time()

    with pytest.raises(TimeoutError, match="did not report ready"):
        await spawner._poll_state(STATE, "unused.log", session_id="s1", nonce="n")

    assert loop.time() - started < 1.0
    assert not transport.reaped.is_set()
    # The spawner owns the abandoned read; closing it finishes the cleanup.
    await spawner.aclose(5.0)
    assert transport.reaped.is_set()
