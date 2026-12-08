"""Launch contract and diagnostic seams for far-side mesh SSH Session Hosts.

Every far-side observation the bridge can make before a fresh launch -- an
earlier launch's authority file (live, exited, foreign or unusable), missing
boot or process evidence, a filtered or unreadable ``/proc`` view, malformed
probe output, an unreachable machine, a probe timeout, destination drift, an
unresolvable profile -- is one row of :data:`ROWS`. Each row states whether
the launch proceeds (``launch``) or is refused
(:class:`RemoteSpawnCleanupPendingError`). A row's ``procfs`` is what the
verified stop's ``/proc`` view check (:func:`.remote_stop.procfs_view_command`)
reports for that far side.

The table is the spec: a launch proceeds only over a far side with no earlier
authority file, a usable boot id and pid 1, and the full ``/proc`` view;
relaunching over an earlier launch is refused. The fuzz cases mutate each
probe field to every wrong JSON shape and check that no shape turns an
earlier launch, or missing evidence, into a launchable far side. Far-side
commands are asserted read-only throughout.

The seam tests then run the real launch against a scripted far side and check
that the mesh spawner's errors, forward and relays never carry far-side text.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import shlex
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn, cast

import pytest
from ssh_manager import SSHConfig, SSHProfileResolutionError

from agent_remote_driver.session_host import bundle as bundle_mod
from agent_remote_driver.session_host import protocol as proto
from agent_bridge.session_host import endpoints as endpoints_mod
from agent_bridge.session_host import ssh_transport as ssh_transport_module
from agent_bridge.session_host import spawner as spawner_module
from agent_bridge.session_host import ssh_spawner as ssh_spawner_module
from agent_bridge.session_host.remote_stop import PROCFS_VIEW_MARKER, STOP_MARKER
from agent_bridge.session_host.spawner import (
    STATE_EXISTS_EXIT,
    CodeSpaceSpawner,
    RemoteLaunchStageError,
    RemoteSpawnCleanupPendingError,
)
from agent_bridge.session_host.ssh_destination import (
    SshDestinationError,
    SshTransportError,
    SshTransportTimeout,
)
from agent_bridge.session_host.ssh_probe import PROBE_MARKER
from agent_bridge.session_host.ssh_remote_scripts import DIRECTORY_SAFE, DIRECTORY_UNSAFE
from agent_bridge.session_host.ssh_spawner import (
    MeshReadyTimeout,
    MeshSshSpawner,
    build_ssh_spawner,
)
from agent_bridge.spawn_target import SpawnTarget

#: The filesystem helper's mode word, right after its quoted code.
_CHECK, _CREATE = "' check ", "' create "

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


def _view(view: str) -> str:
    return f"{PROCFS_VIEW_MARKER}{view}\n"


#: The ``/proc`` view readings a row can script (see :mod:`.remote_stop`).
FULL = _view("full")


LIVE = {100: ("present", "1"), 101: ("present", "2")}
GONE = {100: ("absent", ""), 101: ("zombie", "2")}
BOTH_ABSENT = {100: ("absent", ""), 101: ("absent", "")}
HOST_ONLY = {100: ("present", "1"), 101: ("absent", "")}
CHILD_ONLY = {100: ("absent", ""), 101: ("present", "2")}
EXITED = _out(GONE)


@dataclass(frozen=True)
class Row:
    """One far-side observation and whether a fresh launch proceeds."""

    id: str
    outputs: tuple[Output, ...]
    spawn: str
    procfs: Output = FULL


def _held(id: str, *outputs: Output, procfs: Output = FULL) -> Row:
    """An observation a fresh launch must not proceed over."""
    return Row(id, outputs, "refuse", procfs)


#: The earlier launch's authority with other processes, all gone.
OTHER_PIDS = _out(
    {200: ("absent", ""), 201: ("zombie", "2")}, pid=200, host_pid=200, child_pid=201,
)
#: No earlier authority file, a usable boot id and pid 1.
CLEAN = _out(GONE, absent=True)


ROWS: tuple[Row, ...] = (
    # No earlier launch: the fresh launch proceeds. Processes the probe was
    # not asked about (an earlier launch's pids, alive or not) change nothing.
    Row("no-authority-pids-gone", (CLEAN,), "launch"),
    Row("no-authority-pids-live", (_out(LIVE, absent=True),), "launch"),
    Row("no-authority-pids-unlisted", (json.dumps(_probe({})),), "launch"),
    # An earlier launch's authority file: relaunching over it is refused,
    # whether its Host is live or provably gone.
    _held("live", _out(LIVE), EXITED),
    _held(
        "live-child-exited",
        _out(HOST_ONLY, state="child_exited"), _out(BOTH_ABSENT, state="child_exited"),
    ),
    _held("live-other-nonce", _out(LIVE, nonce="m")),
    _held("live-bad-relay-spec", _out(LIVE, reverse_forwards=["0.0.0.0:1:2"])),
    _held("dead", _out(GONE)),
    _held("dead-zombies", _out({100: ("zombie", "1"), 101: ("zombie", "2")})),
    _held("dead-rebooted", _out(LIVE, probe_boot="new-boot")),
    _held("dead-after-child-exited", _out(BOTH_ABSENT, state="child_exited")),
    _held("dead-other-nonce", _out(GONE, nonce="m")),
    _held("dead-other-pids", OTHER_PIDS),
    _held("foreign-session", _out(LIVE, session_id="s2")),
    _held("authority-malformed", _out(LIVE, status="malformed")),
    _held("authority-unreadable", _out(LIVE, status="unreadable")),
    _held("authority-skipped", _out(LIVE, status="skipped")),
    _held("authority-host-pid-text", _out(LIVE, host_pid="100")),
    _held("authority-empty-boot-id", _out(LIVE, boot_id="")),
    _held("authority-stopped-but-running", _out(LIVE, state="stopped")),
    _held("start-time-mismatch", _out({100: ("present", "9"), 101: ("present", "2")})),
    _held("lone-host-survivor", _out(HOST_ONLY)),
    _held("lone-child-survivor", _out(CHILD_ONLY)),
    _held("pids-unlisted", _out({})),
    _held("pids-unreadable", _out({100: ("unreadable", ""), 101: ("unreadable", "")})),
    # No usable boot id or process table: nothing could ever be proven gone.
    _held("no-authority-no-boot-id", _out(GONE, absent=True, probe_boot="")),
    _held("no-authority-no-pid-1", _out(GONE, absent=True, init=None)),
    _held("no-authority-pid-1-unreadable", _out(GONE, absent=True, init=("unreadable", ""))),
    _held("no-authority-pid-1-absent", _out(GONE, absent=True, init=("absent", ""))),
    _held("no-boot-id-processes-live", _out(LIVE, probe_boot="")),
    # A /proc view the verified stop could not confirm an exit through.
    _held("procfs-filtered", CLEAN, procfs=_view("filtered")),
    _held("procfs-unreadable", CLEAN, procfs=_view("unreadable")),
    _held("procfs-garbled", CLEAN, procfs="full"),
    _held("procfs-unknown-view", CLEAN, procfs=_view("partial")),
    _held("procfs-failed", CLEAN, procfs=ConnectionError("no route to host")),
    _held("procfs-timeout", CLEAN, procfs=SshTransportTimeout("timed out")),
    # Probe output that cannot be read.
    _held("output-not-json", "not json"),
    _held("output-foreign-marker", json.dumps({"marker": "other"})),
    _held("output-truncated", CLEAN[: len(CLEAN) // 2]),
    # The machine itself cannot be inspected.
    _held("unreachable", ConnectionError("no route to host")),
    _held(
        "connection-lost",
        SshTransportError("the mesh SSH Session Host probe lost its SSH connection"),
    ),
    _held("probe-timeout", asyncio.TimeoutError()),
    _held("transport-timeout", SshTransportTimeout("timed out")),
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
    """Far-side double answering each probe from a scripted sequence.

    The ``/proc`` view check (:func:`.remote_stop.procfs_view_command`) is
    answered with ``procfs``, the state directory check
    (:func:`.ssh_remote_scripts.private_directory_check`) with ``directory``.
    """

    boundary = "ssh"
    host_alias = "mesh-a"

    def __init__(
        self, outputs: tuple[Output, ...], procfs: Output = FULL,
        directory: Output | tuple[int, str] = DIRECTORY_SAFE,
    ) -> None:
        self.outputs = _fresh(outputs)
        self.procfs = _fresh((procfs,))[0]
        self.directory = directory
        self.commands: list[str] = []
        self.remote_dir = REMOTE_DIR

    async def run(self, command: str, *, timeout: float = 60.0, raw_stdout: bool = False) -> tuple[int, str, str]:
        self.commands.append(command)
        if DIRECTORY_SAFE in command:
            if isinstance(self.directory, tuple):
                return self.directory[0], self.directory[1], ""
            output = self.directory
        elif PROCFS_VIEW_MARKER in command:
            output = self.procfs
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

    def assert_read_only(self) -> None:
        for command in self.commands:
            assert STOP_MARKER not in command, "a fresh launch never asks a Host to stop"
            if DIRECTORY_SAFE in command:
                # The helper's code names mkdir/chmod; only ``check`` runs here.
                assert _CHECK in command and _CREATE not in command, command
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


_LAUNCHED = object()


async def _spawn_outcome(
    outputs: tuple[Output, ...], monkeypatch: pytest.MonkeyPatch, *, procfs: Output = FULL,
    directory: Output | tuple[int, str] = DIRECTORY_SAFE,
) -> str:
    async def fake_spawn(self: Any, child_argv: list[str], **kwargs: Any) -> object:
        return _LAUNCHED

    monkeypatch.setattr(CodeSpaceSpawner, "spawn", fake_spawn)
    transport = _FakeTransport(outputs, procfs, directory)
    spawner = _spawner(transport)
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
@pytest.mark.parametrize("row", ROWS, ids=_IDS)
async def test_spawn_follows_the_contract(row: Row, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = await _spawn_outcome(row.outputs, monkeypatch, procfs=row.procfs)
    assert outcome == row.spawn


@pytest.mark.asyncio
@pytest.mark.parametrize("directory", [
    DIRECTORY_UNSAFE, (1, DIRECTORY_SAFE), (0, SECRET), "",
    ConnectionError(SECRET), SshTransportTimeout("timed out"),
], ids=["unsafe", "failed", "malformed", "empty", "unreachable", "timeout"])
async def test_spawn_trusts_no_probe_without_a_private_state_directory(
    directory: Output | tuple[int, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A clean probe alone cannot launch: an "absent" authority file only
    # counts in a state directory no other account could replace.
    assert await _spawn_outcome((CLEAN,), monkeypatch, directory=directory) == "refuse"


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
    "clean": lambda: _probe(GONE),
}
#: Probe fields of a launchable far side that must hold their exact value.
_CLEAN_REQUIRED: tuple[tuple[str, ...], ...] = (
    ("marker",), ("authority",), ("boot_id",), ("procs",), ("procs", "1"),
    ("procs", "1", "status"),
)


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


#: Every (base, field) pair; a clean far side has no authority record fields.
_FUZZ = [
    (base, path)
    for base in _BASES
    for path in (*_PATHS, *_CLEAN_REQUIRED[-2:])
    if not (base == "clean" and path[0] == "record" and len(path) > 1)
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base", "path"), _FUZZ, ids=[f"{base}-{'.'.join(path)}" for base, path in _FUZZ],
)
async def test_wrong_shaped_probe_fields_never_launch_over_an_earlier_launch(
    base: str, path: tuple[str, ...], monkeypatch: pytest.MonkeyPatch,
) -> None:
    for value in _WRONG_SHAPES:
        shape = "missing" if value is _MISSING else json.dumps(value)
        outputs: tuple[Output, ...] = (_mutated(_BASES[base](), path, value),)
        # Any other exception type escapes _spawn_outcome and fails the case.
        spawn = await _spawn_outcome(outputs, monkeypatch)
        case = f"{base} {'.'.join(path)}={shape}: spawn={spawn}"
        if base != "clean" or path in _CLEAN_REQUIRED:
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
        #: Raw receipt text, read in place of ``state`` when set.
        self.state_text: str | None = None
        #: Replies to the state directory's read-only check and its creation.
        self.directory_check = (0, DIRECTORY_SAFE, "")
        self.directory_create = (0, DIRECTORY_SAFE, "")
        self.reverse = list(reverse or [])
        self.commands: list[str] = []
        self.pushed: list[str] = []
        self.verify_calls = 0
        self.remote_dir: str | None = None

    def launched(self) -> bool:
        return any("setsid nohup" in command for command in self.commands)

    async def verify_file(self, local_path: str, remote_path: str) -> bool:
        self.verify_calls += 1
        return self.verified

    async def push_file(self, local_path: str, remote_path: str) -> None:
        self.pushed.append(remote_path)

    async def path_exists(self, remote_path: str) -> bool:
        raise AssertionError("a mesh bundle is verified, never trusted by name")

    async def run(self, command: str, *, timeout: float = 60.0, raw_stdout: bool = False) -> tuple[int, str, str]:
        self.commands.append(command)
        if DIRECTORY_SAFE in command:
            return self.directory_create if _CREATE in command else self.directory_check
        if PROCFS_VIEW_MARKER in command:
            return 0, FULL, ""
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
            if self.state_text is not None:
                return 0, self.state_text, ""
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
_READY = _authority(
    nonce=NONCE, protocol_version=proto.PROTOCOL_VERSION, lifetime_policy="acp",
)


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
    assert _Forward.instances[-1].kw == {"redact_diagnostics": True, "exact_forwards": True}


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


@pytest.mark.parametrize(("fields", "text"), [
    ({"stage": "launch", "returncode": 1, "stderr_present": True},
     "remote Session Host launch failed (rc=1, stderr present)"),
    ({"stage": "preflight", "returncode": 2, "stderr_present": False},
     "remote Session Host bundle preflight failed (rc=2, stderr empty)"),
    ({"stage": "launch"}, "remote Session Host launch failed"),
    ({"stage": "launch", "returncode": True, "stderr_present": 1},
     "remote Session Host launch failed"),
    ({"stage": SECRET, "returncode": 1, "stderr_present": True},
     "remote Session Host launch stage failed"),
    ({}, "remote Session Host launch stage failed"),
])
def test_stage_errors_render_only_their_validated_fields(
    fields: dict[str, Any], text: str,
) -> None:
    error = RemoteLaunchStageError(f"remote Session Host launch failed: {SECRET}", **fields)

    rendered = error.value_free()

    assert str(rendered) == text
    assert SECRET not in repr(vars(rendered))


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


class _ForeignStageError(RemoteLaunchStageError):
    """A stage error subclass whose rendering this module does not control."""

    def value_free(self) -> RemoteLaunchStageError:
        return RemoteLaunchStageError(SECRET, stage="launch")


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
async def test_mesh_redacts_a_stage_error_subclass_instead_of_rendering_it() -> None:
    # Only the exact stage error type is rendered from its fields: a
    # subclass's ``value_free`` is foreign code and is never trusted.
    async def raise_subclass(argv: list[str]) -> list[str]:
        raise _ForeignStageError(SECRET, stage="launch", returncode=1, stderr_present=True)

    spawner = _spawner(_MeshFarSide(state=_READY), ready_timeout=5)
    spawner.prepare_child = raise_subclass

    with pytest.raises(RuntimeError) as caught:
        await spawner.spawn(["copilot"], session_id="s1")

    assert type(caught.value) is RuntimeError
    assert str(caught.value) == "the mesh SSH Session Host launch failed (_ForeignStageError)"
    _assert_value_free(caught.value)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
async def test_mesh_renders_a_propagated_stage_error_from_its_fields() -> None:
    # A stage error raised outside the redacted boundary (here by a callback)
    # still carries raw output in its message; only its fields cross.
    async def raise_stage_error(argv: list[str]) -> list[str]:
        raise RemoteLaunchStageError(
            f"remote Session Host launch failed: {SECRET}",
            stage="launch", returncode=1, stderr_present=True,
        )

    spawner = _spawner(_MeshFarSide(state=_READY), ready_timeout=5)
    spawner.prepare_child = raise_stage_error

    with pytest.raises(RemoteLaunchStageError) as caught:
        await spawner.spawn(["copilot"], session_id="s1")

    assert str(caught.value) == "remote Session Host launch failed (rc=1, stderr present)"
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
@pytest.mark.parametrize("policy", ["missing", None, "legacy", "cli"])
async def test_mesh_ready_requires_the_acp_lifetime_policy(policy: str | None) -> None:
    # The verified stop terminates only an ``acp`` Host, so a Host running
    # under any other policy could never be stopped: it is never "ready".
    state = dict(_READY)
    if policy == "missing":
        del state["lifetime_policy"]
    else:
        state["lifetime_policy"] = policy
    far = _MeshFarSide(state=state)

    with pytest.raises(MeshReadyTimeout):
        await _spawner(far, ready_timeout=0.2).spawn(["copilot"], session_id="s1")


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
@pytest.mark.parametrize("rc", [1, 255])
async def test_a_failed_receipt_read_is_never_parsed(rc: int) -> None:
    # Output of a read that did not succeed is never taken for the receipt,
    # however well formed it is; the poll waits for a read that succeeds.
    far = _MeshFarSide(state=_READY)
    reads: list[str] = []
    scripted = far.run

    async def run(command: str, *, timeout: float = 60.0, raw_stdout: bool = False) -> tuple[int, str, str]:
        reply = await scripted(command, timeout=timeout)
        if command.startswith("cat "):
            reads.append(command)
            return rc, reply[1], ""
        return reply

    far.run = run  # type: ignore[method-assign]

    with pytest.raises(MeshReadyTimeout) as caught:
        await _spawner(far, ready_timeout=0.2).spawn(["copilot"], session_id="s1")

    _assert_value_free(caught.value)
    assert len(reads) > 1
    assert all("|| true" not in command for command in reads)
    assert _Forward.instances == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
async def test_a_too_deeply_nested_receipt_is_not_ready_yet() -> None:
    # json raises RecursionError, not ValueError, on deep nesting; it must
    # keep the launch waiting like any other unparseable receipt.
    far = _MeshFarSide()
    far.state_text = "[" * 100_000

    with pytest.raises(MeshReadyTimeout) as caught:
        await _spawner(far, ready_timeout=0.2).spawn(["copilot"], session_id="s1")

    _assert_value_free(caught.value)
    reads = [command for command in far.commands if command.startswith("cat ")]
    assert len(reads) > 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
@pytest.mark.parametrize("source", ["transport", "spawner"])
async def test_mesh_refuses_a_launch_that_would_carry_a_credential_relay(source: str) -> None:
    # A relay rides its own SSH connection, which the machine-identity guard
    # never checks: the launch is refused before any SSH call, detached even
    # inside a caller's handler.
    relay = ["4100:127.0.0.1:4100"]
    far = _MeshFarSide(state=_READY, reverse=relay if source == "transport" else None)
    admissions = _Admissions()
    kwargs: dict[str, Any] = {"reverse_forwards": relay} if source == "spawner" else {}
    spawner = _spawner(far, ready_timeout=5, launch_admission=admissions, **kwargs)

    with pytest.raises(RemoteSpawnCleanupPendingError, match="credential relays") as caught:
        try:
            raise RuntimeError(SECRET)
        except RuntimeError:
            await spawner.spawn(["copilot"], session_id="s1")

    _assert_value_free(caught.value)
    assert far.commands == [] and far.pushed == [] and far.verify_calls == 0
    assert admissions.calls == []
    assert _Relay.instances == [] and _Forward.instances == []


@pytest.mark.asyncio
async def test_build_ssh_spawner_refuses_a_transport_carrying_relays() -> None:
    target = SpawnTarget(type="ssh", host="mesh-a", project="proj", cwd="/w")
    far = _MeshFarSide(reverse=["4100:127.0.0.1:4100"])

    with pytest.raises(ValueError, match="credential relays") as caught:
        try:
            raise RuntimeError(SECRET)
        except RuntimeError:
            await build_ssh_spawner(target, transport=cast(Any, far))

    _assert_value_free(caught.value)
    assert far.commands == []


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


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
@pytest.mark.parametrize(("shell", "expected"), [(None, "bash"), ("sh", "sh"), ("ZSH", "zsh")])
async def test_mesh_launch_runs_under_the_targets_login_shell(
    shell: str | None, expected: str,
) -> None:
    target = SpawnTarget(
        type="ssh", host="mesh-a", project="proj", cwd="/w", ssh_shell=shell,
    )
    far = _MeshFarSide(state=_READY)
    spawner = await build_ssh_spawner(
        target, transport=cast(Any, far), ready_timeout=5, launch_admission=_Admissions(),
    )

    await spawner.spawn(["copilot"], session_id="s1")

    [launch] = [command for command in far.commands if "setsid nohup" in command]
    assert shlex.split(launch)[:2] == [expected, "-lc"]
    # The support check resolves python3 in the same login shell as the launch.
    [preflight] = [command for command in far.commands if "--support-json" in command]
    assert shlex.split(preflight)[:2] == [expected, "-lc"]
    assert shlex.split(shlex.split(preflight)[2])[:3] == ["python3", "-I", "-S"]


# -- durable admission, binding and detached errors -------------------------


async def _fail_after_suspending() -> NoReturn:
    # The failure reaches the awaiting task by being thrown into it from a
    # pending future: the path on which CPython chains every frame's handled
    # exception onto whatever unwinds past it.
    loop = asyncio.get_running_loop()
    failing: asyncio.Future[None] = loop.create_future()
    loop.call_soon(failing.set_exception, RuntimeError(SECRET))
    await failing
    raise AssertionError("the future did not fail")


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
async def test_a_failure_after_suspending_stays_detached_inside_a_callers_handler() -> None:
    def preflight() -> Any:
        far = _MeshFarSide(state=_READY)
        scripted = far.run

        async def run(command: str, *, timeout: float = 60.0, raw_stdout: bool = False) -> tuple[int, str, str]:
            if "--support-json" in command:
                await _fail_after_suspending()
            return await scripted(command, timeout=timeout)

        far.run = run  # type: ignore[method-assign]
        return _spawner(far, ready_timeout=5).spawn(["copilot"], session_id="s1")

    def remote_dir() -> Any:
        target = SpawnTarget(type="ssh", host="mesh-a", project="proj", cwd="/w")
        home = _Home("/home/u")
        home.home_dir = _fail_after_suspending  # type: ignore[method-assign]
        return build_ssh_spawner(target, transport=cast(Any, home))

    for call in (preflight, remote_dir):
        error = await _under_a_handled_error(call)
        _assert_value_free(error)
        assert error.__suppress_context__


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
@pytest.mark.usefixtures("_launchable")
async def test_mesh_trusts_no_absent_authority_in_a_replaceable_state_directory() -> None:
    # Another account that could swap the state directory (or a link on the
    # way to it) could hide an earlier launch's authority file from the probe.
    far = _MeshFarSide(state=_READY)
    far.directory_check = (0, DIRECTORY_UNSAFE, "")

    with pytest.raises(RemoteSpawnCleanupPendingError, match="not private") as caught:
        await _spawner(far).spawn(["copilot"], session_id="s1")

    _assert_value_free(caught.value)
    [check] = far.commands
    assert DIRECTORY_SAFE in check and _CHECK in check and _CREATE not in check
    assert shlex.quote(STATE.rsplit("/", 1)[0]) in check


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
@pytest.mark.parametrize("reply", [
    (0, DIRECTORY_UNSAFE, ""), (1, DIRECTORY_SAFE, ""), (0, SECRET, SECRET),
], ids=["unsafe", "failed", "malformed"])
async def test_mesh_creates_the_state_directory_privately_before_admitting_a_launch(
    reply: tuple[int, str, str],
) -> None:
    far = _MeshFarSide(state=_READY)
    far.directory_create = reply
    admission = _Admissions()

    with pytest.raises(RemoteSpawnCleanupPendingError, match="state directory") as caught:
        await _spawner(far, launch_admission=admission).spawn(["copilot"], session_id="s1")

    _assert_value_free(caught.value)
    assert admission.calls == []
    assert not far.launched()
    assert not any(STOP_MARKER in command for command in far.commands)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
async def test_mesh_launch_finds_its_state_directory_already_private() -> None:
    far = _MeshFarSide(state=_READY)

    await _spawner(far, ready_timeout=5).spawn(["copilot"], session_id="s1")

    [create] = [c for c in far.commands if DIRECTORY_SAFE in c and _CREATE in c]
    [launch] = [c for c in far.commands if "setsid nohup" in c]
    assert far.commands.index(create) < far.commands.index(launch)
    assert shlex.quote(STATE.rsplit("/", 1)[0]) in create


@pytest.mark.asyncio
@pytest.mark.usefixtures("_launchable")
async def test_mesh_launch_starts_nothing_over_an_authority_that_appeared(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The probe found no authority, but one appeared before the launch command
    # ran: the command leaves it in place and starts nothing, and the bridge
    # neither stops nor cleans up a launch it does not own.
    far = _MeshFarSide(launch=(STATE_EXISTS_EXIT, SECRET, SECRET), state=_READY)

    with caplog.at_level(logging.DEBUG), pytest.raises(
        RemoteSpawnCleanupPendingError, match="nothing was launched",
    ) as caught:
        await _spawner(far, ready_timeout=5).spawn(["copilot"], session_id="s1")

    _assert_value_free(caught.value)
    assert SECRET not in caplog.text
    [launch] = [command for command in far.commands if "setsid nohup" in command]
    assert f"exit {STATE_EXISTS_EXIT}" in launch
    assert f"rm -f {shlex.quote(STATE)}" not in launch and "rm -f" not in launch
    after = far.commands[far.commands.index(launch) + 1:]
    assert after == [], "nothing runs on the far side after a refused launch"
    assert _Forward.instances == []


def _probe_reply(output: str) -> Callable[..., Any]:
    async def run(command: str, *, timeout: float = 60.0, raw_stdout: bool = False) -> tuple[int, str, str]:
        if DIRECTORY_SAFE in command:
            return 0, DIRECTORY_SAFE, ""
        return 0, output, ""

    return run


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

    def refused() -> Any:
        far = _MeshFarSide()
        far.run = _probe_reply(_out(LIVE))  # type: ignore[method-assign]
        return _spawner(far).spawn(["copilot"], session_id="s1")

    def unrecoverable() -> Any:
        return _spawner(_MeshFarSide()).recover_record("s1")

    for call in (failed_stage, unadmitted, unsupported, refused, unrecoverable):
        error = await _under_a_handled_error(call)
        _assert_value_free(error)
        assert error.__suppress_context__


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["mesh-b", None])
async def test_build_ssh_spawner_refuses_a_transport_for_another_profile(
    alias: str | None,
) -> None:
    target = SpawnTarget(type="ssh", host="mesh-a", project="proj", cwd="/w")
    far = _MeshFarSide()
    far.host_alias = cast(Any, alias)

    error = await _under_a_handled_error(
        lambda: build_ssh_spawner(target, transport=cast(Any, far)),
    )

    assert type(error) is ValueError
    assert str(error) == "the supplied transport does not reach this target's SSH profile"
    _assert_value_free(error)
    assert error.__suppress_context__
    assert far.commands == [] and far.remote_dir is None


class _Home:
    """A launch transport whose far-side home resolves to ``reply``."""

    host_alias = "mesh-a"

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
    (SshTransportTimeout(SECRET), TimeoutError),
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
