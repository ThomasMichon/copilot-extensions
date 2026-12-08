"""Read-only far-side probe of mesh SSH Session Hosts.

Covers the probe script, strict parsing of its output, identity
classification and authority-record validation. Any output that does not
have exactly the probe's shape must be inconclusive (``ConnectionError``),
never a reading that could classify a Host dead.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any

import pytest

from agent_bridge.session_host.deferred_cleanup import DeferredCleanup
from agent_bridge.session_host.spawner import RemoteHostDeadError
from agent_bridge.session_host.ssh_destination import SshDestinationError, SshTransportError
from agent_bridge.session_host.ssh_probe import (
    MAX_PID,
    PROBE_MARKER,
    AuthorityProbe,
    ProcessProbe,
    build_probe_command,
    checked_remote_path,
    host_liveness,
    parse_authority,
    parse_probe_output,
    probe_host,
    process_identity,
)

STATE = "/home/u/.agent-bridge/session-hosts/host-s1.json"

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
    """Far side answering every probe with one scripted output."""

    def __init__(self, output: str, *, rc: int = 0, err: str = "") -> None:
        self.output = output
        self.rc = rc
        self.err = err
        self.commands: list[str] = []

    async def run(self, command: str, *, timeout: float = 60.0) -> tuple[int, str, str]:
        self.commands.append(command)
        return self.rc, self.output, self.err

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
    exited = subprocess.Popen([sys.executable, "-c", "pass"])
    exited.wait()  # reaped: its pid names no process
    state = tmp_path / "host-s1.json"
    state.write_text(json.dumps(_authority(host_pid=os.getpid(), child_pid=exited.pid)))

    probe = await _run_local_probe(str(state), [])

    assert probe.authority == "present"
    assert probe.boot_id
    assert probe.process(os.getpid()).status == "present"
    assert probe.process(os.getpid()).ticks
    assert probe.process(exited.pid).status == "absent"
    # A recorded pid no kernel can issue is a corrupt record, not a dead Host.
    state.write_text(json.dumps(_authority(host_pid=os.getpid(), child_pid=MAX_PID + 7)))
    with pytest.raises(ConnectionError):
        await _run_local_probe(str(state), [])
    assert (await _run_local_probe(str(tmp_path / "none.json"), [])).authority == "absent"
    state.write_text("{not json")
    assert (await _run_local_probe(str(state), [])).authority == "malformed"
    assert "kill" not in build_probe_command(str(state), [1, 2])


@linux_only
@pytest.mark.asyncio
async def test_a_processes_only_probe_reads_pid_1() -> None:
    """PID 1 is a valid request; the script must read it, not drop it."""
    probe = await _run_local_probe("", [1])

    assert probe.authority == "skipped"
    assert 1 in probe.procs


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
     {"boot_id": ["boot"]},
     # Ranges: no PID above the kernel limit, no port outside TCP's range.
     {"port": 0}, {"port": 65536}, {"port": -1}, {"child_pid": MAX_PID + 1},
     {"host_pid": MAX_PID + 1, "pid": MAX_PID + 1}, {"host_pid": -5, "pid": -5}],
)
def test_parse_authority_rejects_unbound_records(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        parse_authority(_authority(**overrides), "s1")


@pytest.mark.parametrize(
    ("overrides", "check"),
    [({"port": 65536}, "port"), ({"child_pid": MAX_PID + 1}, "child_pid"),
     ({"host_pid": MAX_PID + 1, "pid": MAX_PID + 1}, "pid")],
)
def test_out_of_range_authority_fields_name_the_check_not_the_value(
    overrides: dict[str, Any], check: str,
) -> None:
    with pytest.raises(ValueError) as excinfo:
        parse_authority(_authority(**overrides), "s1")

    assert f"failed: {check}" in str(excinfo.value)
    assert not any(str(value) in str(excinfo.value) for value in overrides.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pids",
    [[True], [1.5], ["100"], [0], [-1], [MAX_PID + 1], [None], [[100]], "100", {100: 1}, None],
    ids=["bool", "float", "string", "zero", "negative", "above-max", "null", "nested",
         "str-container", "dict-container", "null-container"],
)
async def test_invalid_probe_pids_are_inconclusive_and_never_sent(pids: Any) -> None:
    transport = _FakeTransport(_raw_probe())

    with pytest.raises(ValueError):
        build_probe_command(STATE, pids)
    with pytest.raises(ConnectionError) as excinfo:
        await probe_host(transport, STATE, pids)

    assert not isinstance(excinfo.value, RemoteHostDeadError)
    assert transport.commands == []
    assert "100" not in str(excinfo.value)


@pytest.mark.parametrize("path", [None, 0, [], b"", False])
def test_a_falsy_non_string_probe_path_is_refused(path: Any) -> None:
    with pytest.raises(ValueError):
        build_probe_command(path, [100])


@pytest.mark.parametrize("record", [None, [], "record", 7])
def test_a_non_object_authority_record_is_rejected(record: Any) -> None:
    with pytest.raises(ValueError):
        parse_authority(record, "s1")


@pytest.mark.asyncio
@pytest.mark.parametrize("output", [None, b"{}", 7])
async def test_non_text_probe_output_is_inconclusive(output: Any) -> None:
    with pytest.raises(ConnectionError) as excinfo:
        await probe_host(_FakeTransport(output), STATE)

    assert not isinstance(excinfo.value, RemoteHostDeadError)
    with pytest.raises(ConnectionError):
        parse_probe_output(output)


@pytest.mark.parametrize("output", [
    # A repeated name would otherwise read as its last value: present -> absent.
    _raw_probe(authority="present", record={"pid": 7})[:-1]
    + ', "authority": "absent", "record": null}',
    _raw_probe(procs={"100": {"status": "live", "ticks": "1"}}).replace(
        '"status": "live"', '"status": "live", "status": "absent"'),
    _raw_probe()[:-1] + ', "extra": NaN}',
])
def test_a_probe_reply_must_be_strict_json(output: str) -> None:
    with pytest.raises(ConnectionError, match="unreadable"):
        parse_probe_output(output)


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
        _raw_probe(procs={"0": _ABSENT}),
        _raw_probe(procs={str(MAX_PID + 1): _ABSENT}),
        _raw_probe(procs={"100": {"status": "alive", "ticks": "1"}}),
        _raw_probe(procs={"100": {"status": "present", "ticks": ""}}),
        _raw_probe(procs={"100": {"status": "present", "ticks": "1e3"}}),
        _raw_probe(procs={"100": {"status": "zombie"}}),
        _raw_probe(procs={"100": {"status": "zombie", "ticks": ""}}),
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
@pytest.mark.parametrize(
    "path",
    ["relative/host-s1.json", "/home/u/../v/host-s1.json", "//home/u/host-s1.json",
     "/home/u/host-s1.json/", "/", "/home/u/host\n.json"],
)
async def test_an_invalid_probe_path_is_inconclusive_and_never_sent(path: str) -> None:
    transport = _FakeTransport(_raw_probe())

    with pytest.raises(ValueError):
        build_probe_command(path, [100])
    with pytest.raises(ConnectionError) as excinfo:
        await probe_host(transport, path, [100])

    assert not isinstance(excinfo.value, RemoteHostDeadError)
    assert transport.commands == []
    # "" deliberately skips the authority read and still probes processes.
    assert checked_remote_path(STATE) == STATE
    build_probe_command("", [100])


# -- strict schema: every field missing, null, of the wrong type or shape ----

#: One value of every JSON type; each case below skips the types that are valid.
_JSON_VALUES: dict[str, Any] = {
    "null": None, "int": 7, "bool": True, "float": 1.5, "string": "x",
    "array": ["present"], "object": {"present": 1},
}
_MISSING = object()


def _field_cases(
    field: str, valid: set[str], base: dict[str, Any] | None = None,
) -> list[Any]:
    cases = [pytest.param(field, _MISSING, base, id=f"{field}-missing")]
    cases.extend(
        pytest.param(field, value, base, id=f"{field}-{kind}")
        for kind, value in _JSON_VALUES.items() if kind not in valid
    )
    return cases


_TOP_LEVEL_CASES = [
    *_field_cases("marker", set()),
    *_field_cases("authority", set()),
    # A null record is the valid "no authority" reading.
    *_field_cases("record", {"null"}),
    *_field_cases("boot_id", {"string"}),
    *_field_cases("procs", set()),
]


@pytest.mark.parametrize(("field", "value", "_base"), _TOP_LEVEL_CASES)
def test_every_malformed_top_level_field_is_inconclusive(
    field: str, value: Any, _base: Any,
) -> None:
    data: dict[str, Any] = json.loads(_raw_probe(procs={"100": _ABSENT}))
    if value is _MISSING:
        data.pop(field)
    else:
        data[field] = value

    with pytest.raises(ConnectionError) as excinfo:
        parse_probe_output(json.dumps(data))
    assert not isinstance(excinfo.value, RemoteHostDeadError)


_PRESENT = {"status": "present", "ticks": "1"}
_READING_CASES = [
    # A missing ticks value defaults to "", which only an absent reading allows.
    *_field_cases("status", set(), _PRESENT),
    *_field_cases("ticks", set(), _PRESENT),
    *[
        pytest.param("reading", value, None, id=f"reading-{kind}")
        for kind, value in _JSON_VALUES.items() if kind != "object"
    ],
]


@pytest.mark.parametrize(("field", "value", "base"), _READING_CASES)
def test_every_malformed_process_reading_is_inconclusive(
    field: str, value: Any, base: dict[str, Any] | None,
) -> None:
    reading: Any
    if field == "reading":
        reading = value
    else:
        reading = dict(base or {})
        if value is _MISSING:
            reading.pop(field)
        else:
            reading[field] = value

    with pytest.raises(ConnectionError) as excinfo:
        parse_probe_output(_raw_probe(procs={"100": reading}))
    assert not isinstance(excinfo.value, RemoteHostDeadError)


@pytest.mark.parametrize(
    "value", [["present"], {"present": 1}, [], {}], ids=["array", "object", "empty-array",
                                                       "empty-object"],
)
@pytest.mark.parametrize("field", ["authority", "status"])
def test_unhashable_authority_or_status_is_inconclusive_not_a_type_error(
    field: str, value: Any,
) -> None:
    # Membership tests on a list or dict would raise TypeError and escape the
    # inconclusive classification; values are type-checked first.
    if field == "authority":
        output = _raw_probe(authority=value)
    else:
        output = _raw_probe(procs={"100": {"status": value, "ticks": "1"}})

    with pytest.raises(ConnectionError):
        parse_probe_output(output)


@pytest.mark.parametrize(
    "output",
    [
        pytest.param("", id="empty"),
        pytest.param("[" * 100_000, id="deeply-nested"),
        pytest.param("null", id="json-null"),
        pytest.param("[]", id="json-array"),
        pytest.param('"text"', id="json-string"),
        pytest.param("7", id="json-number"),
        pytest.param("\udcff", id="lone-surrogate"),
    ],
)
def test_unparseable_probe_output_is_inconclusive(output: str) -> None:
    with pytest.raises(ConnectionError):
        parse_probe_output(output)


def test_a_well_formed_probe_still_parses() -> None:
    probe = parse_probe_output(_probe_output(LIVE, authority=_authority()))

    assert probe.authority == "present"
    assert probe.process(100) == ProcessProbe("present", "1")
    assert parse_probe_output(_raw_probe(procs={"100": {"status": "absent"}})).process(
        100,
    ).gone


# -- error messages never echo far-side values -------------------------------

_SECRET = "SENTINEL-7f3a"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output", "rc", "err"),
    [
        pytest.param(_SECRET, 1, _SECRET, id="probe-failed"),
        pytest.param(_SECRET, 1, "", id="probe-failed-no-stderr"),
        pytest.param(_SECRET, 0, "", id="unrecognised"),
        pytest.param(_raw_probe(procs={_SECRET: _ABSENT}), 0, "", id="bad-process-key"),
        pytest.param(
            _raw_probe(procs={"100": {"status": _SECRET, "ticks": "1"}}), 0, "",
            id="bad-process-status",
        ),
        pytest.param(
            _raw_probe(procs={"100": {"status": "present", "ticks": _SECRET}}), 0, "",
            id="bad-start-time",
        ),
        pytest.param(_raw_probe(authority=_SECRET), 0, "", id="bad-authority-status"),
        pytest.param(_raw_probe(boot_id=[_SECRET]), 0, "", id="bad-boot-id"),
    ],
)
async def test_probe_errors_never_echo_far_side_output(output: str, rc: int, err: str) -> None:
    with pytest.raises(ConnectionError) as excinfo:
        await probe_host(_FakeTransport(output, rc=rc, err=err), STATE, [100])

    assert _SECRET not in str(excinfo.value)
    if rc:
        expected = "stderr present" if err else "stderr empty"
        assert f"rc={rc}, {expected}" in str(excinfo.value)


@pytest.mark.asyncio
async def test_an_invalid_probe_path_is_not_echoed() -> None:
    path = f"/home/{_SECRET}/../host-s1.json"
    with pytest.raises(ConnectionError) as excinfo:
        await probe_host(_FakeTransport(_raw_probe()), path, [100])

    assert _SECRET not in str(excinfo.value)


@pytest.mark.parametrize(
    ("overrides", "failed"),
    [
        pytest.param({"session_id": _SECRET}, "session_id", id="session"),
        pytest.param({"state": _SECRET}, "state", id="state"),
        pytest.param({"version": 7}, "version", id="version"),
        pytest.param({"pid": 7, "host_pid": 8}, "pid", id="pid"),
        pytest.param({"port": -7}, "port", id="port"),
    ],
)
def test_authority_mismatch_names_failed_checks_not_values(
    overrides: dict[str, Any], failed: str,
) -> None:
    with pytest.raises(ValueError) as excinfo:
        parse_authority(_authority(**overrides), "s1")

    message = str(excinfo.value)
    assert f"failed: {failed}" in message
    for value in overrides.values():
        assert str(value) not in message


# -- transport failures: value-free, unchained, bounded ----------------------

_LEAK = "user@leaky-host.example: Permission denied SENTINEL-7f3a"


def _assert_value_free(exc: BaseException) -> None:
    """Neither the error, its chain nor its frameless traceback echoes ``_LEAK``."""
    assert exc.__cause__ is None
    assert exc.__context__ is None
    rendered = "".join(traceback.format_exception(type(exc), exc, None))
    for text in (str(exc), repr(exc), rendered):
        assert "leaky-host" not in text and _SECRET not in text, text


class _ThrowingTransport:
    def __init__(self, error: BaseException) -> None:
        self.error = error

    async def run(self, command: str, *, timeout: float = 60.0) -> tuple[int, str, str]:
        raise self.error


class _StallingTransport:
    """Ignores its ``timeout`` and never answers."""

    def __init__(self) -> None:
        self.timeouts: list[float] = []

    async def run(self, command: str, *, timeout: float = 60.0) -> tuple[int, str, str]:
        self.timeouts.append(timeout)
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")


class _ReplyTransport:
    def __init__(self, reply: Any) -> None:
        self.reply = reply

    async def run(self, command: str, *, timeout: float = 60.0) -> Any:
        return self.reply


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        pytest.param(ConnectionError(_LEAK), "failed", id="ssh-manager-connection"),
        pytest.param(RuntimeError(_LEAK), "failed", id="runtime"),
        pytest.param(OSError(_LEAK), "failed", id="os"),
        pytest.param(FileNotFoundError(2, _LEAK, "ssh"), "failed", id="ssh-binary-missing"),
        pytest.param(ValueError(_LEAK), "failed", id="value"),
        pytest.param(TypeError(_LEAK), "failed", id="type"),
        pytest.param(TimeoutError(_LEAK), "timed out", id="timeout"),
        pytest.param(asyncio.TimeoutError(_LEAK), "timed out", id="asyncio-timeout"),
    ],
)
async def test_every_transport_failure_is_value_free_and_inconclusive(
    error: Exception, outcome: str,
) -> None:
    with pytest.raises(ConnectionError) as caught:
        await probe_host(_ThrowingTransport(error), STATE, [100])

    assert type(caught.value) is ConnectionError
    assert not isinstance(caught.value, RemoteHostDeadError)
    assert str(caught.value) == f"far-side Session Host probe {outcome}"
    _assert_value_free(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [SshDestinationError("drift"), SshTransportError("the mesh SSH Session Host command failed")],
)
async def test_the_transports_own_value_free_errors_pass_through(error: Exception) -> None:
    with pytest.raises(SshDestinationError) as caught:
        await probe_host(_ThrowingTransport(error), STATE, [100])

    assert caught.value is error


@pytest.mark.asyncio
async def test_one_deadline_bounds_a_transport_that_ignores_its_timeout() -> None:
    transport = _StallingTransport()
    started = time.monotonic()
    with pytest.raises(ConnectionError) as caught:
        await probe_host(transport, STATE, [100], timeout=0.1)

    assert time.monotonic() - started < 2.0
    assert str(caught.value) == "far-side Session Host probe timed out"
    assert transport.timeouts == [0.1]
    _assert_value_free(caught.value)


@pytest.mark.asyncio
async def test_cancellation_propagates_from_the_transport() -> None:
    with pytest.raises(asyncio.CancelledError):
        await probe_host(_ThrowingTransport(asyncio.CancelledError()), STATE, [100])


@pytest.mark.asyncio
async def test_cancelling_a_stalled_probe_propagates() -> None:
    task = asyncio.create_task(probe_host(_StallingTransport(), STATE, [100], timeout=60))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(None, id="none"),
        pytest.param((0, _raw_probe()), id="two-items"),
        pytest.param([0, _raw_probe(), ""], id="list"),
        pytest.param((True, _raw_probe(), ""), id="bool-rc"),
        pytest.param(("0", _raw_probe(), ""), id="text-rc"),
        pytest.param((0, _raw_probe(), b"err"), id="bytes-stderr"),
        pytest.param((0, None, ""), id="no-stdout"),
        pytest.param((0, _raw_probe().encode(), ""), id="bytes-stdout"),
        pytest.param((1, _SECRET, [_SECRET]), id="list-stderr"),
    ],
)
async def test_a_malformed_transport_reply_is_inconclusive(reply: Any) -> None:
    with pytest.raises(ConnectionError) as caught:
        await probe_host(_ReplyTransport(reply), STATE, [100])

    assert not isinstance(caught.value, RemoteHostDeadError)
    _assert_value_free(caught.value)


@pytest.mark.parametrize(
    "output",
    ["", "null", "[]", "{", "\ufeff{}", "1" * 5000, "[" * 100_000],
)
def test_unparseable_output_is_unchained(output: str) -> None:
    with pytest.raises(ConnectionError) as caught:
        parse_probe_output(output)

    _assert_value_free(caught.value)


def test_unparseable_output_is_unchained_inside_a_callers_handler() -> None:
    """The caller's own handled exception is never attached as context."""
    try:
        raise ValueError(_LEAK)
    except ValueError:
        with pytest.raises(ConnectionError) as caught:
            parse_probe_output('{"boot_id": "' + _SECRET)

    _assert_value_free(caught.value)


@pytest.mark.asyncio
async def test_a_transport_failure_is_unchained_inside_a_callers_handler() -> None:
    try:
        raise ValueError(_LEAK)
    except ValueError:
        with pytest.raises(ConnectionError) as caught:
            await probe_host(_ThrowingTransport(RuntimeError(_LEAK)), STATE, [100])

    assert str(caught.value) == "far-side Session Host probe failed"
    _assert_value_free(caught.value)


def test_probe_output_is_parsed_as_received_not_stripped() -> None:
    """Whitespace around the JSON is tolerated by JSON itself."""
    probe = parse_probe_output(f"\n  {_raw_probe(boot_id='boot')}  \n")

    assert probe.boot_id == "boot"


@pytest.mark.parametrize(
    "boot_id",
    [
        " boot", "boot ", "boot\n", "bo ot", "\tboot", "boot\x00",
        "b\u00f6ot", "boot\ud800", "boot\u200b",
    ],
)
def test_a_malformed_boot_id_is_never_a_reboot(boot_id: str) -> None:
    """Never stripped into a match nor compared into a false reboot."""
    with pytest.raises(ConnectionError) as caught:
        parse_probe_output(_raw_probe(boot_id=boot_id))

    assert not isinstance(caught.value, RemoteHostDeadError)
    _assert_value_free(caught.value)


@pytest.mark.parametrize(
    "boot_id", [" boot", "boot ", "bo ot", "boot\n", "b\u00f6ot", "boot\ud800", "boot\u200b"],
)
def test_a_malformed_recorded_boot_id_is_rejected(boot_id: str) -> None:
    with pytest.raises(ValueError, match="failed: boot_id"):
        parse_authority(_authority(boot_id=boot_id), "s1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        pytest.param((255, "", ""), id="exit-255"),
        pytest.param((255, _raw_probe(), f"Connection reset by peer {_SECRET}"), id="255-with-output"),
        pytest.param((1, _raw_probe(), "client_loop: send disconnect: Broken pipe"), id="broken-pipe"),
    ],
)
async def test_an_ssh_failure_reported_as_an_exit_code_is_inconclusive(reply: Any) -> None:
    """Even with a well-formed probe on stdout, a failed ``ssh`` is never a reading."""
    with pytest.raises(ConnectionError) as caught:
        await probe_host(_ReplyTransport(reply), STATE, [100])

    assert not isinstance(caught.value, RemoteHostDeadError)
    _assert_value_free(caught.value)


class _SlowCleanupTransport:
    """Shields the reaping of its cancelled ``ssh`` like ssh-manager does."""

    def __init__(self) -> None:
        self.reaped = False

    async def _reap(self) -> None:
        await asyncio.sleep(0.5)
        self.reaped = True

    async def run(self, command: str, *, timeout: float = 60.0) -> tuple[int, str, str]:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            reap = asyncio.ensure_future(self._reap())
            while not reap.done():
                try:
                    await asyncio.shield(reap)
                except asyncio.CancelledError:
                    pass
            raise
        raise AssertionError("unreachable")


@pytest.mark.asyncio
async def test_the_probe_deadline_does_not_wait_for_shielded_cleanup() -> None:
    transport = _SlowCleanupTransport()
    cleanup = DeferredCleanup()
    started = time.monotonic()
    with pytest.raises(ConnectionError) as caught:
        await probe_host(transport, STATE, [100], timeout=0.1, cleanup=cleanup)

    assert time.monotonic() - started < 0.1 + 0.15
    assert str(caught.value) == "far-side Session Host probe timed out"
    _assert_value_free(caught.value)
    # The caller's tracker owns the unfinished reap and finishes it on close.
    assert not transport.reaped and cleanup.pending == 1
    await cleanup.aclose(timeout=5)
    assert transport.reaped and cleanup.pending == 0
