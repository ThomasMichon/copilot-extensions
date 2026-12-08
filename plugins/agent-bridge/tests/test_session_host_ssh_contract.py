"""Launch contract and diagnostic seams for far-side mesh SSH Session Hosts.

Every far-side observation the bridge can make about an earlier Host before
it launches -- a live or exited Host, a reboot, a missing or foreign
authority, malformed probe output, missing boot or process evidence, a
surviving session member, an unreachable machine, a probe timeout,
destination drift, an unresolvable profile -- is one row of :data:`ROWS`.
Each row states whether a launch proceeds (``launch``) or is refused
(:class:`RemoteSpawnCleanupPendingError`), both for a fresh session and for
one whose indexed launch was registered (:meth:`MeshSshSpawner.expect_record`).
A row's ``census`` is what the verified stop's read-only session census
(:mod:`.remote_stop`, ``inspect_only``) reports for that far side.

The table is the spec: every non-definitive observation refuses. The fuzz
cases mutate each probe field to every wrong JSON shape and check that no
shape turns a live Host into a launchable one. Far-side commands are asserted
read-only throughout.

The seam tests then run the real launch against a scripted far side and check
that the mesh spawner's errors, forward and relays never carry far-side text.
"""

from __future__ import annotations

import ast
import asyncio
import copy
import hashlib
import json
import logging
import shlex
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest
from ssh_manager import SSHConfig, SSHProfileResolutionError

from agent_remote_driver.session_host import bundle as bundle_mod
from agent_remote_driver.session_host import protocol as proto
from agent_bridge.session_host import endpoints as endpoints_mod
from agent_bridge.session_host import ssh_transport as ssh_transport_module
from agent_bridge.session_host import spawner as spawner_module
from agent_bridge.session_host import ssh_spawner as ssh_spawner_module
from agent_bridge.session_host.host_index import HostRecord
from agent_bridge.session_host.remote_stop import STOP_MARKER
from agent_bridge.session_host.spawner import (
    CodeSpaceSpawner,
    RemoteLaunchStageError,
    RemoteSpawnCleanupPendingError,
)
from agent_bridge.session_host.ssh_destination import (
    SshDestinationError,
    SshTransportError,
    pinned_config,
)
from agent_bridge.session_host.ssh_probe import PROBE_MARKER
from agent_bridge.session_host.ssh_spawner import (
    MeshReadyTimeout,
    MeshSshSpawner,
    build_ssh_spawner,
)
from agent_bridge.spawn_target import SpawnTarget

STATE = "/home/u/.agent-bridge/session-hosts/host-s1.json"
REMOTE_DIR = "/home/u/.cache/agent-bridge/session-host"
MACHINE_ID = "0123456789abcdef0123456789abcdef"
DESTINATION = {
    "hostname": "machine-a.example", "port": "22", "user": "u", "machine_id": MACHINE_ID,
}
_FORBIDDEN = ("kill", "unlink", "remove(", "rm ")
#: Far-side text a redacted mesh error or log must never carry.
SECRET = "u@machine-a.example:/home/u/private"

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


INIT = ("present", "1")


def _probe(
    procs: dict[int, tuple[str, str]], *, record: dict[str, Any] | None = None,
    status: str | None = None, boot_id: str = "boot", init: tuple[str, str] | None = INIT,
) -> dict[str, Any]:
    listed = dict(procs) if init is None else {1: init, **procs}
    return {
        "marker": PROBE_MARKER,
        "authority": status or ("absent" if record is None else "present"),
        "record": record,
        "boot_id": boot_id,
        "procs": {
            str(pid): {"status": state, "ticks": ticks}
            for pid, (state, ticks) in listed.items()
        },
    }


def _out(
    procs: dict[int, tuple[str, str]], *, probe_boot: str = "boot",
    status: str | None = None, absent: bool = False, init: tuple[str, str] | None = INIT,
    **authority: Any,
) -> str:
    record = None if absent or status else _authority(**authority)
    return json.dumps(
        _probe(procs, record=record, status=status, boot_id=probe_boot, init=init)
    )


def _verdict(state: str, reason: str) -> str:
    verdict = {"state": state, "reason": reason, "authority": "kept"}
    return STOP_MARKER + json.dumps(verdict)


#: The census verdicts a row can script (see :mod:`.remote_stop`).
EMPTY = _verdict("gone", "host exited")
REBOOTED = _verdict("gone", "far side rebooted")
MEMBERS = _verdict("pending", "session members outlived the host")


LIVE = {100: ("present", "1"), 101: ("present", "2")}
GONE = {100: ("absent", ""), 101: ("zombie", "2")}
BOTH_ABSENT = {100: ("absent", ""), 101: ("absent", "")}
HOST_ONLY = {100: ("present", "1"), 101: ("absent", "")}
CHILD_ONLY = {100: ("absent", ""), 101: ("present", "2")}
EXITED = _out(GONE)


@dataclass(frozen=True)
class Row:
    """One far-side observation and whether each launch proceeds."""

    id: str
    outputs: tuple[Output, ...]
    spawn_fresh: str
    spawn_expected: str
    census: Output = EMPTY


def _held(
    id: str, *outputs: Output, spawn_fresh: str = "refuse", census: Output = EMPTY,
) -> Row:
    """A non-definitive observation: refuse an indexed launch."""
    return Row(id, outputs, spawn_fresh, "refuse", census)


#: The earlier launch's authority with other processes, all gone.
OTHER_PIDS = _out(
    {200: ("absent", ""), 201: ("zombie", "2")}, pid=200, host_pid=200, child_pid=201,
)


ROWS: tuple[Row, ...] = (
    # Definitive: a live Host for this launch.
    Row("live", (_out(LIVE), EXITED), "refuse", "refuse"),
    Row(
        "live-child-exited",
        (_out(HOST_ONLY, state="child_exited"), _out(BOTH_ABSENT, state="child_exited")),
        "refuse", "refuse",
    ),
    Row("live-other-nonce", (_out(LIVE, nonce="m"),), "refuse", "refuse"),
    Row("live-bad-relay-spec", (_out(LIVE, reverse_forwards=["0.0.0.0:1:2"]),), "refuse", "refuse"),
    # Definitive: every recorded process is proven gone.
    Row("dead", (_out(GONE),), "launch", "launch"),
    Row("dead-zombies", (_out({100: ("zombie", "1"), 101: ("zombie", "2")}),), "launch", "launch"),
    Row("dead-rebooted", (_out(LIVE, probe_boot="new-boot"),), "launch", "launch", REBOOTED),
    Row("dead-after-child-exited", (_out(BOTH_ABSENT, state="child_exited"),), "launch", "launch"),
    # Both processes gone, but the old session is not proven empty.
    _held("dead-session-members", _out(GONE), census=MEMBERS),
    _held(
        "dead-census-unsettled", _out(GONE),
        census=_verdict("pending", "session census unsettled"),
    ),
    _held(
        "dead-process-view-filtered", _out(GONE),
        census=_verdict("pending", "process view filtered"),
    ),
    _held("dead-census-failed", _out(GONE), census=ConnectionError("no route to host")),
    _held("dead-census-garbled", _out(GONE), census="not a verdict"),
    # An authority that is dead but names another launch than the index.
    _held("dead-other-nonce", _out(GONE, nonce="m"), spawn_fresh="launch"),
    _held("dead-other-pids", OTHER_PIDS, spawn_fresh="launch"),
    # No authority: an indexed launch proceeds only once its session is empty.
    Row("no-authority-pids-gone", (_out(GONE, absent=True),), "launch", "launch"),
    _held(
        "no-authority-pids-live", _out(LIVE, absent=True), spawn_fresh="launch",
        census=_verdict("pending", "a recorded pid is present without an authority"),
    ),
    _held(
        "no-authority-session-members", _out(GONE, absent=True), spawn_fresh="launch",
        census=MEMBERS,
    ),
    _held(
        "no-authority-pids-unlisted", json.dumps(_probe({})), spawn_fresh="launch",
        census=_verdict("pending", "process evidence unreadable"),
    ),
    # No usable boot id or process table: nothing could ever be proven gone.
    _held("no-authority-no-boot-id", _out(GONE, absent=True, probe_boot="")),
    _held("no-authority-no-pid-1", _out(GONE, absent=True, init=None)),
    _held("no-authority-pid-1-unreadable", _out(GONE, absent=True, init=("unreadable", ""))),
    _held("no-authority-pid-1-absent", _out(GONE, absent=True, init=("absent", ""))),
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


def stop_args(command: str) -> dict[str, Any]:
    """The JSON arguments a :func:`.remote_stop.remote_stop_command` carries."""
    script = shlex.split(command)[-1]
    first = script.splitlines()[0]
    assert first.startswith("ARGS = "), first
    args: dict[str, Any] = json.loads(ast.literal_eval(first[len("ARGS = "):]))
    return args


class _FakeTransport:
    """Far-side double answering each probe from a scripted sequence.

    A session census (a :mod:`.remote_stop` command) is answered with
    ``census``; it must be the read-only ``inspect_only`` form.
    """

    boundary = "ssh"
    host_alias = "mesh-a"

    def __init__(self, outputs: tuple[Output, ...], census: Output = EMPTY) -> None:
        self.outputs = _fresh(outputs)
        self.census = _fresh((census,))[0]
        self.commands: list[str] = []
        self.remote_dir = REMOTE_DIR
        self.expected_destination: dict[str, str] | None = dict(DESTINATION)

    async def run(self, command: str, *, timeout: float = 60.0) -> tuple[int, str, str]:
        self.commands.append(command)
        if STOP_MARKER in command:
            output = self.census
        else:
            output = self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]
        if isinstance(output, BaseException):
            raise output
        return 0, output, ""

    async def home_dir(self) -> str:
        return "/home/u"

    def ssh_config(self) -> SSHConfig:
        return SSHConfig(host_alias="mesh-a")

    def endpoint_extra(self) -> dict[str, Any]:
        return {"remote_dir": REMOTE_DIR}

    def reverse_forwards(self) -> list[str]:
        return []

    def censuses(self) -> list[dict[str, Any]]:
        return [stop_args(command) for command in self.commands if STOP_MARKER in command]

    def assert_read_only(self) -> None:
        for command in self.commands:
            if STOP_MARKER in command:
                args = stop_args(command)
                assert args["inspect"] is True and args["retire"] is False, args
                continue
            assert not any(word in command for word in _FORBIDDEN), command


@pytest.fixture(autouse=True)
def _fast_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ssh_spawner_module, "_POLL_INTERVAL", 0.01)


class _Admissions:
    """A recording ``launch_admission``; ``fail`` makes it refuse."""

    def __init__(self, *, fail: BaseException | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail = fail

    async def __call__(self, session_id: str, nonce: str) -> None:
        self.calls.append((session_id, nonce))
        if self.fail is not None:
            raise self.fail


def _spawner(transport: Any, **kwargs: Any) -> MeshSshSpawner:
    kwargs.setdefault("launch_admission", _Admissions())
    return MeshSshSpawner(cast(Any, transport), remote_dir=REMOTE_DIR, **kwargs)


def _endpoint() -> dict[str, Any]:
    config = pinned_config(SSHConfig(host_alias="mesh-a"), DESTINATION)
    endpoint = endpoints_mod.endpoint_from_ssh_config(
        config, 4242, 0, kind="ssh", reverse_forwards=[],
        extra={
            "mesh_host": "mesh-a", "remote_dir": REMOTE_DIR,
            "ssh_destination": dict(DESTINATION),
        },
    )
    loaded: dict[str, Any] = json.loads(json.dumps(endpoint))
    return loaded


def _indexed(**overrides: Any) -> HostRecord:
    values: dict[str, Any] = {
        "session_id": "s1", "port": 4242, "host_pid": 100, "child_pid": 101,
        "state_file": STATE, "nonce": "n", "boundary": "ssh", "endpoint": _endpoint(),
        "extra": {"remote_authority_v2": True},
    }
    values.update(overrides)
    return HostRecord(**values)


_LAUNCHED = object()


async def _spawn_outcome(
    outputs: tuple[Output, ...], monkeypatch: pytest.MonkeyPatch, *, expected: bool,
    census: Output = EMPTY,
) -> str:
    async def fake_spawn(self: Any, child_argv: list[str], **kwargs: Any) -> object:
        return _LAUNCHED

    monkeypatch.setattr(CodeSpaceSpawner, "spawn", fake_spawn)
    transport = _FakeTransport(outputs, census)
    spawner = _spawner(transport)
    if expected:
        spawner.expect_record(_indexed())
    try:
        result: object = await spawner.spawn(["copilot"], session_id="s1")
    except RemoteSpawnCleanupPendingError as exc:
        assert exc.__cause__ is None and exc.__context__ is None
        return "refuse"
    finally:
        transport.assert_read_only()
    assert result is _LAUNCHED
    return "launch"


@pytest.mark.asyncio
@pytest.mark.parametrize("expected", [False, True], ids=["fresh", "indexed"])
@pytest.mark.parametrize("row", ROWS, ids=_IDS)
async def test_spawn_follows_the_contract(
    row: Row, expected: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    want = row.spawn_expected if expected else row.spawn_fresh
    outcome = await _spawn_outcome(row.outputs, monkeypatch, expected=expected, census=row.census)
    assert outcome == want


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
async def test_wrong_shaped_probe_fields_never_launch_over_a_live_host(
    base: str, path: tuple[str, ...], monkeypatch: pytest.MonkeyPatch,
) -> None:
    for value in _WRONG_SHAPES:
        shape = "missing" if value is _MISSING else json.dumps(value)
        outputs: tuple[Output, ...] = (_mutated(_BASES[base](), path, value),)
        # Any other exception type escapes _spawn_outcome and fails the case.
        spawn = await _spawn_outcome(outputs, monkeypatch, expected=True)
        case = f"{base} {'.'.join(path)}={shape}: spawn={spawn}"
        if base == "live":
            assert spawn == "refuse", case
        else:
            assert spawn in ("launch", "refuse"), case


# -- launch seams: value-free errors, forward and relays --------------------


_HOST_SUPPORT = {
    "contract": "agent-remote-driver.session-host",
    "version": 1,
    "protocol_version": proto.PROTOCOL_VERSION,
    "modes": ["headless"],
    "headless_backends": ["native-acp"],
    "transports": ["tcp-frame"],
    "lifetime_policies": ["acp"],
}


class _Forward:
    """Stand-in for ``ssh_manager.LocalForward``."""

    instances: list[_Forward] = []

    def __init__(self, config: Any, remote_port: Any, **kw: Any) -> None:
        self.kw = kw
        _Forward.instances.append(self)

    async def establish(self) -> int:
        return 49555

    async def cancel(self) -> None:
        return None


class _Relay:
    """Stand-in for ``ssh_manager.SupervisedRelayForward``; fails to start."""

    instances: list[_Relay] = []

    def __init__(self, config: Any, relay_port: Any, **kw: Any) -> None:
        self.kw = kw
        _Relay.instances.append(self)

    async def start(self) -> None:
        raise RuntimeError(f"bind failed for {SECRET}")

    async def stop(self) -> None:
        return None


class _MeshFarSide:
    """A scripted mesh machine for one whole launch.

    ``launch`` is the detached launch's reply, or an exception it raises.
    """

    boundary = "ssh"
    host_alias = "mesh-a"

    def __init__(
        self, *, verified: bool = True, preflight: tuple[int, str, str] | None = None,
        launch: tuple[int, str, str] | Exception = (0, "", ""),
        state: dict[str, Any] | None = None, reverse: list[str] | None = None,
    ) -> None:
        self.verified = verified
        self.preflight = preflight or (0, json.dumps(_HOST_SUPPORT), "")
        self.launch = launch
        self.state = state
        self.reverse = list(reverse or [])
        self.commands: list[str] = []
        self.pushed: list[str] = []
        self.verify_calls = 0
        self.remote_dir: str | None = None
        self.expected_destination: dict[str, str] | None = None

    def launched(self) -> bool:
        return any("setsid nohup" in command for command in self.commands)

    async def verify_file(self, local_path: str, remote_path: str) -> bool:
        self.verify_calls += 1
        return self.verified

    async def push_file(self, local_path: str, remote_path: str) -> None:
        self.pushed.append(remote_path)

    async def path_exists(self, remote_path: str) -> bool:
        raise AssertionError("a mesh bundle is verified, never trusted by name")

    async def run(self, command: str, *, timeout: float = 60.0) -> tuple[int, str, str]:
        self.commands.append(command)
        if PROBE_MARKER in command:
            return 0, json.dumps(_probe({}, record=None)), ""
        if STOP_MARKER in command:
            verdict = {"state": "gone", "reason": "host exited", "authority": "retired"}
            return 0, STOP_MARKER + json.dumps(verdict), ""
        if "--support-json" in command:
            return self.preflight
        if "setsid nohup" in command:
            if isinstance(self.launch, Exception):
                raise self.launch
            return self.launch
        if command.startswith("cat "):
            if self.state is None:
                return 0, "", ""
            return 0, json.dumps({"session_id": "s1", "nonce": NONCE, **self.state}), ""
        raise AssertionError(f"unexpected far-side command: {command[:40]}")

    async def home_dir(self) -> str:
        return "/home/u"

    def ssh_config(self) -> SSHConfig:
        return SSHConfig(host_alias="mesh-a")

    def endpoint_extra(self) -> dict[str, Any]:
        return {"remote_dir": REMOTE_DIR}

    def reverse_forwards(self) -> list[str]:
        return list(self.reverse)


NONCE = "launch-nonce"
#: The version-2 receipt a launched Host publishes once it runs.
_READY = _authority(nonce=NONCE, protocol_version=proto.PROTOCOL_VERSION)


@pytest.fixture
def _launchable(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    _Forward.instances.clear()
    _Relay.instances.clear()
    monkeypatch.setattr(spawner_module, "new_nonce", lambda: NONCE)
    monkeypatch.setattr(
        bundle_mod, "build_session_host_bundle",
        lambda *a, **k: (Path("session-host-abc123.pyz"), "abc123"),
    )
    monkeypatch.setattr("ssh_manager.LocalForward", _Forward)
    monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", _Relay)
    yield
    _Forward.instances.clear()
    _Relay.instances.clear()


def _assert_value_free(exc: BaseException) -> None:
    assert SECRET not in str(exc)
    assert exc.__cause__ is None and exc.__context__ is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
async def test_mesh_launch_verifies_the_bundle_and_redacts_its_forward() -> None:
    far = _MeshFarSide(verified=False, state=_READY)

    spawned = await _spawner(far, ready_timeout=5).spawn(["copilot"], session_id="s1")

    assert spawned.local_port == 49555
    assert far.verify_calls == 1
    assert far.pushed == [f"{REMOTE_DIR}/session-host-abc123.pyz"]
    assert _Forward.instances[-1].kw == {"redact_diagnostics": True}


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
@pytest.mark.parametrize("stage", ["preflight", "launch"])
async def test_mesh_launch_errors_carry_no_far_side_output(stage: str) -> None:
    failed = (1, SECRET, SECRET)
    far = (
        _MeshFarSide(preflight=failed) if stage == "preflight"
        else _MeshFarSide(launch=failed, state=_READY)
    )

    with pytest.raises(
        RemoteLaunchStageError, match=f"remote Session Host .*{stage} failed",
    ) as caught:
        await _spawner(far, ready_timeout=5).spawn(["copilot"], session_id="s1")

    _assert_value_free(caught.value)
    assert "rc=1, stderr present" in str(caught.value)


async def _failing_callback(argv: list[str]) -> list[str]:
    raise RuntimeError(f"remote Session Host launch failed: {SECRET}")


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
@pytest.mark.parametrize("source", ["prepare_child", "transport"])
async def test_mesh_redacts_foreign_errors_whatever_their_wording(source: str) -> None:
    # Only the spawner's own error types keep their text, never an error that
    # merely starts like one.
    far = _MeshFarSide(state=_READY)
    spawner = _spawner(far, ready_timeout=5)
    if source == "prepare_child":
        spawner.prepare_child = _failing_callback
    else:
        far.launch = RuntimeError(f"remote Session Host launch failed: {SECRET}")

    with pytest.raises(RuntimeError) as caught:
        await spawner.spawn(["copilot"], session_id="s1")

    assert type(caught.value) is RuntimeError
    assert str(caught.value) == "the mesh SSH Session Host launch failed (RuntimeError)"
    _assert_value_free(caught.value)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
async def test_mesh_ready_timeout_never_reads_the_host_log() -> None:
    far = _MeshFarSide(state=None)

    with pytest.raises(MeshReadyTimeout, match="did not report ready") as caught:
        await _spawner(far, ready_timeout=0.2).spawn(["copilot"], session_id="s1")

    _assert_value_free(caught.value)
    assert not any(command.startswith(("cat ", "tail ")) and ".log" in command
                   for command in far.commands)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
@pytest.mark.parametrize("state", [
    {"version": 1},
    {"host_start_ticks": None},
    {"boot_id": ""},
    {"child_pid": 1},
    {"pid": 99},
    {"nonce": "other"},
    {"session_id": "s2"},
    {"state": "starting"},
    {"protocol_version": proto.PROTOCOL_VERSION + 1},
    {"protocol_version": None},
    {"protocol_version": True},
], ids=lambda state: next(iter(state)) + "=" + json.dumps(next(iter(state.values()))))
async def test_mesh_ready_requires_the_full_identity_of_this_launch(
    state: dict[str, Any],
) -> None:
    # A receipt that the verified stop could not use, or that names another
    # launch or protocol than the preflight accepted, is never "ready".
    far = _MeshFarSide(state={**_READY, **state})

    with pytest.raises(MeshReadyTimeout):
        await _spawner(far, ready_timeout=0.2).spawn(["copilot"], session_id="s1")


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
async def test_mesh_relay_failure_logs_no_far_side_detail(
    caplog: pytest.LogCaptureFixture,
) -> None:
    far = _MeshFarSide(state=_READY, reverse=["4100:127.0.0.1:4100"])

    with caplog.at_level(logging.WARNING, logger=spawner_module.log.name):
        spawned = await _spawner(far, ready_timeout=5).spawn(["copilot"], session_id="s1")

    assert spawned.relay == []
    assert _Relay.instances and all(
        relay.kw.get("redact_diagnostics") is True for relay in _Relay.instances
    )
    warnings = [r for r in caplog.records if "continuing auth-light" in r.getMessage()]
    assert len(warnings) == 1
    assert not warnings[0].exc_info
    assert "stage=start, RuntimeError" in warnings[0].getMessage()
    assert SECRET not in caplog.text


@pytest.mark.asyncio
async def test_mesh_recover_record_is_inconclusive_and_value_free() -> None:
    far = _MeshFarSide()

    with pytest.raises(ConnectionError, match="not available for s1") as caught:
        await _spawner(far).recover_record("s1")

    _assert_value_free(caught.value)
    assert far.commands == []


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    {"type": "local"},
    {"ssh_shell": "powershell"},
    {"elevated": True},
    {"host": "bad host"},
])
async def test_build_ssh_spawner_rejects_unsupported_targets(overrides: dict[str, Any]) -> None:
    values: dict[str, Any] = {"type": "ssh", "host": "mesh-a", "project": "proj", "cwd": "/w"}
    values.update(overrides)
    far = _MeshFarSide()

    with pytest.raises(ValueError, match="far-side SSH Session Host"):
        await build_ssh_spawner(SpawnTarget(**values), transport=cast(Any, far))


@pytest.mark.asyncio
async def test_build_ssh_spawner_uses_a_per_user_directory_under_home() -> None:
    target = SpawnTarget(type="ssh", host="mesh-a", project="proj", cwd="/w")
    far = _MeshFarSide()

    spawner = await build_ssh_spawner(target, transport=cast(Any, far), ready_timeout=7)

    assert isinstance(spawner, MeshSshSpawner)
    assert cast(Any, far).remote_dir == REMOTE_DIR
    assert spawner._remote_dir == REMOTE_DIR
    assert spawner.boundary == "ssh"


# -- durable admission, binding and detached errors -------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
async def test_mesh_admits_the_launch_durably_before_sending_it() -> None:
    far = _MeshFarSide(state=_READY)
    seen: list[tuple[str, str, bool]] = []

    async def admission(session_id: str, nonce: str) -> None:
        seen.append((session_id, nonce, far.launched()))

    await _spawner(far, ready_timeout=5, launch_admission=admission).spawn(
        ["copilot"], session_id="s1",
    )

    assert seen == [("s1", NONCE, False)]
    assert far.launched()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
async def test_mesh_refuses_to_launch_without_or_against_its_admission() -> None:
    unadmitted = _MeshFarSide(state=_READY)
    with pytest.raises(RemoteSpawnCleanupPendingError, match="no durable launch admission"):
        await _spawner(unadmitted, launch_admission=None).spawn(["copilot"], session_id="s1")
    assert unadmitted.commands == []

    refused = _MeshFarSide(state=_READY)
    admission = _Admissions(fail=RuntimeError(SECRET))
    with pytest.raises(RemoteSpawnCleanupPendingError, match="durably admit") as caught:
        await _spawner(refused, launch_admission=admission).spawn(["copilot"], session_id="s1")
    _assert_value_free(caught.value)
    assert admission.calls == [("s1", NONCE)]
    assert not refused.launched()


@pytest.mark.asyncio
@pytest.mark.parametrize("unbound", [
    {"expected_destination": None},
    {"expected_destination": {**DESTINATION, "machine_id": "f" * 32}},
    {"host_alias": "mesh-b"},
    {"remote_dir": "/home/u/elsewhere"},
])
async def test_mesh_indexed_launch_refuses_an_unbound_transport(
    unbound: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only a transport rebuilt from the record is pinned to its machine; any
    # other would inspect (and relaunch on) whatever the alias resolves to now.
    async def fake_spawn(self: Any, child_argv: list[str], **kwargs: Any) -> object:
        return _LAUNCHED

    monkeypatch.setattr(CodeSpaceSpawner, "spawn", fake_spawn)
    transport = _FakeTransport((_out(GONE),))
    for name, value in unbound.items():
        setattr(transport, name, value)
    spawner = _spawner(transport)
    spawner.expect_record(_indexed())

    with pytest.raises(RemoteSpawnCleanupPendingError, match="not bound"):
        await spawner.spawn(["copilot"], session_id="s1")
    assert transport.commands == []


@pytest.mark.asyncio
@pytest.mark.parametrize("record", [
    {"endpoint": {"kind": "ssh", "remote_dir": REMOTE_DIR}},
    {"boundary": "codespace"},
    {"nonce": ""},
    {"host_pid": True},
    {"child_pid": -1},
])
async def test_mesh_expect_record_rejects_an_invalid_launch(record: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="mesh"):
        _spawner(_FakeTransport((EXITED,))).expect_record(_indexed(**record))


@pytest.mark.asyncio
@pytest.mark.parametrize("pids", [(100, 0), (0, 101), (0, 0)])
async def test_mesh_indexed_launch_without_authority_needs_both_pids(
    pids: tuple[int, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_spawn(self: Any, child_argv: list[str], **kwargs: Any) -> object:
        return _LAUNCHED

    monkeypatch.setattr(CodeSpaceSpawner, "spawn", fake_spawn)
    transport = _FakeTransport((_out(GONE, absent=True),))
    spawner = _spawner(transport)
    spawner.expect_record(_indexed(host_pid=pids[0], child_pid=pids[1]))

    with pytest.raises(RemoteSpawnCleanupPendingError, match="incomplete process pair"):
        await spawner.spawn(["copilot"], session_id="s1")
    assert transport.censuses() == []


@pytest.mark.asyncio
async def test_mesh_census_inspects_the_indexed_or_recorded_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_spawn(self: Any, child_argv: list[str], **kwargs: Any) -> object:
        return _LAUNCHED

    monkeypatch.setattr(CodeSpaceSpawner, "spawn", fake_spawn)
    without = _FakeTransport((_out(GONE, absent=True),))
    spawner = _spawner(without)
    spawner.expect_record(_indexed())
    assert await spawner.spawn(["copilot"], session_id="s1") is _LAUNCHED
    [census] = without.censuses()
    assert (census["pids"], census["nonce_sha256"], census["path"], census["boot"]) == (
        [100, 101], "", "", "",
    )

    recorded = _FakeTransport((_out(GONE),))
    spawner = _spawner(recorded)
    spawner.expect_record(_indexed())
    assert await spawner.spawn(["copilot"], session_id="s1") is _LAUNCHED
    [census] = recorded.censuses()
    assert (census["pids"], census["nonce_sha256"], census["path"], census["boot"]) == (
        [100, 101], hashlib.sha256(b"n").hexdigest(), STATE, "boot",
    )


async def _under_a_handled_error(call: Callable[[], Any]) -> BaseException:
    try:
        raise KeyError(SECRET)
    except KeyError:
        try:
            await call()
        except Exception as exc:  # noqa: BLE001 - the error under test
            return exc
    raise AssertionError("the call did not fail")


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
async def test_mesh_errors_stay_detached_inside_a_callers_handler() -> None:
    def failed_stage() -> Any:
        far = _MeshFarSide(preflight=(1, SECRET, SECRET))
        return _spawner(far).spawn(["copilot"], session_id="s1")

    def unadmitted() -> Any:
        return _spawner(_MeshFarSide(), launch_admission=None).spawn(
            ["copilot"], session_id="s1",
        )

    def unsupported() -> Any:
        target = SpawnTarget(type="ssh", host="mesh-a", project="p", cwd="/w", elevated=True)
        return build_ssh_spawner(target, transport=cast(Any, _MeshFarSide()))

    for call in (failed_stage, unadmitted, unsupported):
        error = await _under_a_handled_error(call)
        _assert_value_free(error)
        assert error.__suppress_context__


@pytest.mark.asyncio
async def test_build_ssh_spawner_binds_a_relaunch_to_its_record() -> None:
    target = SpawnTarget(type="ssh", host="mesh-a", project="proj", cwd="/w")
    admission = _Admissions()

    spawner = await build_ssh_spawner(
        target, record=_indexed(), launch_admission=admission,
        reverse_forwards=["4100:127.0.0.1:4100"],
    )

    transport = cast(Any, spawner.transport)
    assert isinstance(transport, ssh_transport_module.MeshSshTransport)
    assert transport.host_alias == "mesh-a"
    assert transport.expected_destination == DESTINATION
    assert transport.remote_dir == REMOTE_DIR == spawner._remote_dir
    assert transport.reverse_forwards() == ["4100:127.0.0.1:4100"]
    assert spawner._indexed["s1"].binds(transport, spawner._remote_dir)
    assert spawner._launch_admission is admission


@pytest.mark.asyncio
@pytest.mark.parametrize(("host", "record"), [
    ("mesh-b", {}),
    ("mesh-a", {"endpoint": {"kind": "ssh"}}),
    ("mesh-a", {"nonce": ""}),
])
async def test_build_ssh_spawner_refuses_a_record_for_another_launch(
    host: str, record: dict[str, Any],
) -> None:
    target = SpawnTarget(type="ssh", host=host, project="proj", cwd="/w")

    with pytest.raises(RemoteSpawnCleanupPendingError, match="does not name") as caught:
        await build_ssh_spawner(target, record=_indexed(**record))
    _assert_value_free(caught.value)


class _Home:
    """A launch transport whose far-side home resolves to ``reply``."""

    def __init__(self, reply: str | Exception) -> None:
        self.reply = reply
        self.remote_dir: str | None = None

    async def home_dir(self) -> str:
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.mark.asyncio
@pytest.mark.parametrize(("reply", "kind"), [
    (ssh_transport_module.SshRemoteError(SECRET), ConnectionError),
    (RuntimeError(SECRET), ConnectionError),
    (OSError(SECRET), ConnectionError),
    ("relative/home", ConnectionError),
    ("", ConnectionError),
    (TimeoutError(SECRET), TimeoutError),
    (SshDestinationError("the mesh SSH destination drifted"), SshDestinationError),
])
async def test_build_ssh_spawner_normalizes_an_unusable_home(
    reply: str | Exception, kind: type[Exception],
) -> None:
    target = SpawnTarget(type="ssh", host="mesh-a", project="proj", cwd="/w")

    with pytest.raises(kind) as caught:
        await build_ssh_spawner(target, transport=cast(Any, _Home(reply)))

    assert type(caught.value) is kind
    _assert_value_free(caught.value)
