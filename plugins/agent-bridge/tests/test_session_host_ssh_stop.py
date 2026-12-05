"""No-signal lifecycle of far-side mesh SSH Session Hosts.

Covers the read-only probe, identity classification, Host-owned stop, launch
refusal over an unresolved Host and recovery classification. None of these
paths may ever send a signal to, or delete a file on, the far side.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from ssh_manager import SSHConfig

from agent_bridge.session_host import ssh_spawner as ssh_spawner_module
from agent_bridge.session_host.spawner import (
    CodeSpaceSpawner,
    RemoteHostDeadError,
    RemoteSpawnCleanupPendingError,
)
from agent_bridge.session_host.ssh_probe import (
    PROBE_MARKER,
    AuthorityProbe,
    ProcessProbe,
    build_probe_command,
    host_liveness,
    parse_authority,
    probe_host,
    process_identity,
)
from agent_bridge.session_host.ssh_spawner import (
    MeshSshSpawner,
    stop_mesh_host,
    stop_mesh_host_record,
)

STATE = "/home/u/.agent-bridge/session-hosts/host-s1.json"
_FORBIDDEN = ("kill", "unlink", "remove(", "rm ")

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not os.path.isfile("/proc/self/stat"),
    reason="needs a Linux procfs",
)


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


# -- probe script ----------------------------------------------------------


async def _run_local_probe(path: str, pids: list[int]) -> AuthorityProbe:
    class _Local:
        async def run(self, command: str, *, timeout: float = 60.0) -> tuple[int, str, str]:
            proc = await asyncio.create_subprocess_exec(
                "sh", "-c", command,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            out, err = await proc.communicate()
            return proc.returncode or 0, out.decode(), err.decode()

    return await probe_host(_Local(), path, pids)


@linux_only
@pytest.mark.asyncio
async def test_probe_reads_authority_and_classifies_processes(tmp_path: Path) -> None:
    state = tmp_path / "host-s1.json"
    state.write_text(json.dumps(_authority(host_pid=os.getpid(), child_pid=2**22 + 7)))

    probe = await _run_local_probe(str(state), [])

    assert probe.authority == "present"
    assert probe.boot_id
    assert probe.process(os.getpid()).status == "present"
    assert probe.process(os.getpid()).ticks
    assert probe.process(2**22 + 7).status == "absent"
    assert (await _run_local_probe(str(tmp_path / "none.json"), [])).authority == "absent"
    state.write_text("{not json")
    assert (await _run_local_probe(str(state), [])).authority == "malformed"
    assert "kill" not in build_probe_command(str(state), [1, 2])


@linux_only
@pytest.mark.asyncio
async def test_identity_survives_a_command_name_with_spaces() -> None:
    # The process renames itself *after* its start time was recorded, to a
    # command name containing spaces and a parenthesis.
    script = (
        "import ctypes, sys\n"
        "sys.stdin.readline()\n"
        "ctypes.CDLL(None).prctl(15, b'a b) c', 0, 0, 0)\n"
        "print('renamed', flush=True)\n"
        "sys.stdin.readline()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        text=True,
    )
    try:
        before = await _run_local_probe("", [proc.pid])
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write("\n")
        proc.stdin.flush()
        assert proc.stdout.readline().strip() == "renamed"
        after = await _run_local_probe("", [proc.pid])
        stat = Path(f"/proc/{proc.pid}/stat").read_text()
    finally:
        proc.kill()
        proc.wait()

    assert "(a b) c)" in stat
    recorded = before.process(proc.pid).ticks
    assert recorded and after.process(proc.pid).ticks == recorded
    assert process_identity(after, proc.pid, recorded, after.boot_id) == "match"
    # A start time captured with a plain whitespace split is never a match.
    split_parse = stat.split()[21]
    assert split_parse != recorded
    assert process_identity(after, proc.pid, split_parse, after.boot_id) == "unknown"


# -- classification --------------------------------------------------------


@pytest.mark.parametrize(
    ("reading", "boot", "expected"),
    [
        (ProcessProbe("present", "1"), "boot", "match"),
        (ProcessProbe("present", "9"), "boot", "unknown"),
        (ProcessProbe("unreadable"), "boot", "unknown"),
        (ProcessProbe("absent"), "boot", "gone"),
        (ProcessProbe("zombie", "1"), "boot", "gone"),
        (ProcessProbe("present", "1"), "other-boot", "gone"),
        (ProcessProbe("present", "1"), "", "unknown"),
    ],
)
def test_process_identity(reading: ProcessProbe, boot: str, expected: str) -> None:
    probe = AuthorityProbe("skipped", None, boot, {100: reading})

    assert process_identity(probe, 100, "1", "boot") == expected


@pytest.mark.parametrize(
    ("procs", "state", "expected"),
    [
        (LIVE, "running", "live"),
        ({100: ("present", "1"), 101: ("absent", "")}, "child_exited", "live"),
        # The Host waited on its child before publishing child_exited, so a
        # process now holding the child's PID is unrelated.
        ({100: ("present", "1"), 101: ("present", "9")}, "child_exited", "live"),
        ({100: ("absent", ""), 101: ("present", "9")}, "child_exited", "dead"),
        ({100: ("present", "8"), 101: ("present", "9")}, "child_exited", "inconclusive"),
        ({100: ("present", "1"), 101: ("absent", "")}, "running", "inconclusive"),
        ({100: ("absent", ""), 101: ("present", "2")}, "running", "inconclusive"),
        ({100: ("present", "8"), 101: ("absent", "")}, "running", "inconclusive"),
        (GONE, "running", "dead"),
    ],
)
def test_host_liveness(procs: dict[int, tuple[str, str]], state: str, expected: str) -> None:
    probe = AuthorityProbe(
        "present", None, "boot",
        {pid: ProcessProbe(status, ticks) for pid, (status, ticks) in procs.items()},
    )

    assert host_liveness(probe, parse_authority(_authority(state=state), "s1")) == expected


@pytest.mark.parametrize(
    "overrides",
    [{"version": 1}, {"session_id": "s2"}, {"nonce": ""}, {"boot_id": ""},
     {"host_start_ticks": ""}, {"state": "starting"}, {"child_pid": 1},
     # Types are checked, never coerced into some other process's identity.
     {"host_pid": 100.9, "pid": 100.9}, {"child_pid": True}, {"port": "4242"},
     {"host_pid": "100", "pid": "100"}, {"pid": 200}, {"version": "2"},
     {"host_start_ticks": 1}, {"child_start_ticks": "2x"}, {"nonce": 5},
     {"boot_id": ["boot"]}],
)
def test_parse_authority_rejects_unbound_records(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        parse_authority(_authority(**overrides), "s1")


def test_parse_authority_accepts_a_record_naming_only_pid() -> None:
    record = {key: value for key, value in _authority().items() if key != "host_pid"}

    assert parse_authority(record, "s1").host_pid == 100


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "output",
    [
        _raw_probe(procs={"100x": _ABSENT}),
        _raw_probe(procs={"\u00b2": _ABSENT}),
        _raw_probe(procs={"0100": _ABSENT}),
        _raw_probe(procs={"100": {"status": "alive", "ticks": "1"}}),
        _raw_probe(procs={"100": {"status": "present", "ticks": ""}}),
        _raw_probe(procs={"100": {"status": "present", "ticks": "1e3"}}),
        _raw_probe(procs={"100": ["present", "1"]}),
        _raw_probe(procs=[["100", "present"]]),
        _raw_probe(boot_id=7),
        _raw_probe(boot_id=None),
        _raw_probe(authority="present"),
        _raw_probe(authority="absent", record=_authority()),
        _raw_probe(authority="present", record=[100, 101]),
        _raw_probe(authority="gone"),
    ],
)
async def test_malformed_probe_output_is_inconclusive(output: str) -> None:
    with pytest.raises(ConnectionError) as excinfo:
        await probe_host(_FakeTransport(output), STATE)

    assert not isinstance(excinfo.value, RemoteHostDeadError)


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
    endpoint = {"kind": "ssh", "ssh": {"host_alias": "mesh-a", "user": "u"}}
    assert not await stop_mesh_host_record(record, endpoint)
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
    endpoint = {"kind": "ssh", "ssh": {"host_alias": "mesh-a", "user": "u"}}

    assert not await stop_mesh_host_record(record, endpoint)
    assert transport.commands


# -- launch guard and recovery ---------------------------------------------


def _spawner(transport: _FakeTransport) -> MeshSshSpawner:
    return MeshSshSpawner(transport, remote_dir="/home/u/.cache/agent-bridge/session-host")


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
        (None, {}, True),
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
async def test_remote_reap_releases_ownership_only_after_confirmed_stop(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, confirmed: bool,
) -> None:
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
    assert bool(released) is confirmed
