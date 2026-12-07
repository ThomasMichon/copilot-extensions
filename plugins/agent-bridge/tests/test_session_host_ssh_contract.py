"""Launch contract and diagnostic seams for far-side mesh SSH Session Hosts.

Every far-side observation the bridge can make about an earlier Host before
it launches -- a live or exited Host, a reboot, a missing or foreign
authority, malformed probe output, an unreachable machine, a probe timeout,
destination drift, an unresolvable profile -- is one row of :data:`ROWS`.
Each row states whether a launch proceeds (``launch``) or is refused
(:class:`RemoteSpawnCleanupPendingError`), both for a fresh session and for
one whose indexed launch was registered (:meth:`MeshSshSpawner.expect_record`).

The table is the spec: every non-definitive observation refuses. The fuzz
cases mutate each probe field to every wrong JSON shape and check that no
shape turns a live Host into a launchable one. Far-side commands are asserted
read-only throughout.

The seam tests then run the real launch against a scripted far side and check
that the mesh spawner's errors, forward and relays never carry far-side text.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest
from ssh_manager import SSHConfig, SSHProfileResolutionError

from agent_remote_driver.session_host import bundle as bundle_mod
from agent_remote_driver.session_host import protocol as proto
from agent_bridge.session_host import endpoints as endpoints_mod
from agent_bridge.session_host import spawner as spawner_module
from agent_bridge.session_host import ssh_spawner as ssh_spawner_module
from agent_bridge.session_host.host_index import HostRecord
from agent_bridge.session_host.remote_stop import STOP_MARKER
from agent_bridge.session_host.spawner import CodeSpaceSpawner, RemoteSpawnCleanupPendingError
from agent_bridge.session_host.ssh_destination import SshDestinationError, SshTransportError
from agent_bridge.session_host.ssh_probe import PROBE_MARKER
from agent_bridge.session_host.ssh_spawner import MeshSshSpawner, build_ssh_spawner
from agent_bridge.spawn_target import SpawnTarget

STATE = "/home/u/.agent-bridge/session-hosts/host-s1.json"
REMOTE_DIR = "/home/u/.cache/agent-bridge/session-host"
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
    """One far-side observation and whether each launch proceeds."""

    id: str
    outputs: tuple[Output, ...]
    spawn_fresh: str
    spawn_expected: str


def _held(id: str, *outputs: Output, spawn_fresh: str = "refuse") -> Row:
    """A non-definitive observation: refuse an indexed launch."""
    return Row(id, outputs, spawn_fresh, "refuse")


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
    Row("dead-rebooted", (_out(LIVE, probe_boot="new-boot"),), "launch", "launch"),
    Row("dead-after-child-exited", (_out(BOTH_ABSENT, state="child_exited"),), "launch", "launch"),
    # No authority: an indexed launch proceeds only once its PIDs are proven gone.
    Row("no-authority-pids-gone", (_out(GONE, absent=True),), "launch", "launch"),
    _held("no-authority-pids-live", _out(LIVE, absent=True), spawn_fresh="launch"),
    _held("no-authority-no-boot-id", _out(GONE, absent=True, probe_boot=""), spawn_fresh="launch"),
    _held("no-authority-pids-unlisted", json.dumps(_probe({})), spawn_fresh="launch"),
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


@pytest.fixture(autouse=True)
def _fast_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ssh_spawner_module, "_POLL_INTERVAL", 0.01)


def _spawner(transport: Any, **kwargs: Any) -> MeshSshSpawner:
    return MeshSshSpawner(cast(Any, transport), remote_dir=REMOTE_DIR, **kwargs)


def _indexed() -> HostRecord:
    return HostRecord(
        session_id="s1", port=4242, host_pid=100, child_pid=101, state_file=STATE,
        nonce="n", boundary="ssh", endpoint={"kind": "ssh", "remote_dir": REMOTE_DIR},
        extra={"remote_authority_v2": True},
    )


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
    assert await _spawn_outcome(row.outputs, monkeypatch, expected=expected) == want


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
    """A scripted mesh machine for one whole launch."""

    boundary = "ssh"

    def __init__(
        self, *, verified: bool = True, preflight: tuple[int, str, str] | None = None,
        launch: tuple[int, str, str] = (0, "", ""), state: dict[str, Any] | None = None,
        reverse: list[str] | None = None,
    ) -> None:
        self.verified = verified
        self.preflight = preflight or (0, json.dumps(_HOST_SUPPORT), "")
        self.launch = launch
        self.state = state
        self.reverse = list(reverse or [])
        self.commands: list[str] = []
        self.pushed: list[str] = []
        self.verify_calls = 0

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
            return self.launch
        if command.startswith("cat "):
            if self.state is None:
                return 0, "", ""
            return 0, json.dumps({**self.state, "session_id": "s1", "nonce": NONCE}), ""
        raise AssertionError(f"unexpected far-side command: {command[:40]}")

    async def home_dir(self) -> str:
        return "/home/u"

    def ssh_config(self) -> SSHConfig:
        return SSHConfig(host_alias="mesh-a", user="u")

    def endpoint_extra(self) -> dict[str, Any]:
        return {"remote_dir": REMOTE_DIR}

    def reverse_forwards(self) -> list[str]:
        return list(self.reverse)


_READY = {"pid": 100, "child_pid": 101, "port": 4242}
NONCE = "launch-nonce"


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

    with pytest.raises(RuntimeError, match=f"remote Session Host .*{stage} failed") as caught:
        await _spawner(far, ready_timeout=5).spawn(["copilot"], session_id="s1")

    _assert_value_free(caught.value)
    assert "rc=1, stderr present" in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
async def test_mesh_ready_timeout_never_reads_the_host_log() -> None:
    far = _MeshFarSide(state=None)

    with pytest.raises(TimeoutError, match="did not report ready") as caught:
        await _spawner(far, ready_timeout=0.2).spawn(["copilot"], session_id="s1")

    _assert_value_free(caught.value)
    assert not any(command.startswith(("cat ", "tail ")) and ".log" in command
                   for command in far.commands)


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
