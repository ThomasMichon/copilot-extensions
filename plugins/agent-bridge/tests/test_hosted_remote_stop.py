"""A far-side stop goes through the launch's own Host; the bridge never signals.

The far-side script built by ``session_host.remote_stop`` runs here for real
against a local stand-in Session Host: a session leader that listens on
loopback, publishes a version-2 authority (boot id, start times, nonce), answers
ATTACH for its own nonce with HELLO and, on TERMINATE, kills its child and
exits. The script must ask only the Host its authority names, report *gone*
only on positive evidence that the Host, its child and every member of its
session have exited, keep everything else *pending*, and retire the authority
file only when the retired inode still names this launch.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_procutil import no_window_flags

from agent_bridge.session_host.remote_stop import (
    CENSUS_SCANS,
    REASONS,
    STOP_MARKER,
    StopVerdict,
    parse_stop_verdict,
    remote_stop_command,
)

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not Path("/proc/sys/kernel/random/boot_id").exists(),
    reason="the far-side stop reads Linux /proc identity",
)

# POSIX signal for fixture cleanup; the stop tests are Linux-only.
_SIGKILL = int(getattr(signal, "SIGKILL", 9))

NONCE = "this-launch"

# A stand-in Session Host. argv: authority path, events path, nonce, lifetime,
# mode. Modes: obey (kill the child and exit), refuse (close without HELLO),
# ignore (HELLO, then never exit), orphan (leave a session member behind),
# replace (publish a replacement launch's authority, then exit), garble
# (overwrite the authority with garbage, then exit).
_HOST = r"""
import json, os, socket, struct, subprocess, sys
path, events, nonce, lifetime, mode = sys.argv[1:6]

def note(text):
    with open(events, "a", encoding="utf-8") as handle:
        handle.write(text + "\n")

def publish(state):
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    os.replace(temporary, path)

def ticks(pid):
    with open("/proc/%d/stat" % pid, encoding="utf-8") as handle:
        return handle.read().split()[21]

def receive(conn, size):
    data = b""
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        if not chunk:
            return None
        data += chunk
    return data

def frame(conn):
    head = receive(conn, 4)
    if head is None:
        return None
    return receive(conn, struct.unpack(">I", head)[0])

child = subprocess.Popen(["sleep", "60"])
listener = socket.socket()
listener.bind(("127.0.0.1", 0))
listener.listen(4)
port = listener.getsockname()[1]
with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as handle:
    boot = handle.read().strip()
state = {
    "version": 2, "session_id": "s1", "nonce": nonce, "lifetime_policy": lifetime,
    "host_pid": os.getpid(), "child_pid": child.pid, "port": port, "boot_id": boot,
    "host_start_ticks": ticks(os.getpid()), "child_start_ticks": ticks(child.pid),
    "state": "running",
}
publish(state)
print(json.dumps({"child": child.pid}), flush=True)
while True:
    conn, _ = listener.accept()
    attach = frame(conn)
    if attach is None or attach[:1] != b"A" or attach[9:] != nonce.encode() or mode == "refuse":
        note("refused")
        conn.close()
        continue
    note("attach")
    conn.sendall(struct.pack(">I", 1) + b"H")
    if frame(conn) != b"T":
        conn.close()
        continue
    note("terminate")
    if mode == "ignore":
        conn.close()
        continue
    if mode == "orphan":
        orphan = subprocess.Popen(["sleep", "60"])
        note("orphan %d" % orphan.pid)
    if mode == "replace":
        publish({**state, "nonce": "replacement-launch"})
    if mode == "garble":
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
    child.kill()
    child.wait()
    conn.close()
    os._exit(0)
"""


def _stat(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return None
    return raw[raw.rfind(")") + 2:].split()


def _alive(pid: int) -> bool:
    fields = _stat(pid)
    return fields is not None and fields[0] not in ("Z", "X")


def _wait_dead(pid: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(pid)


def _run(command: str) -> StopVerdict:
    words = shlex.split(command)
    assert words[:4] == ["python3", "-I", "-S", "-c"]
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", words[4]],
        capture_output=True, text=True, timeout=90, creationflags=no_window_flags(),
    )
    return parse_stop_verdict(result.returncode, result.stdout)


class _Host:
    """A stand-in Session Host launch and its far-side authority file."""

    def __init__(self, tmp_path: Path, *, mode: str = "obey", lifetime: str = "acp") -> None:
        self.state = tmp_path / "host-s1.json"
        self.events = tmp_path / "events"
        self.events.touch()
        self.process = subprocess.Popen(
            [sys.executable, "-c", _HOST, str(self.state), str(self.events), NONCE, lifetime, mode],
            start_new_session=True, stdout=subprocess.PIPE, text=True,
            creationflags=no_window_flags(),
        )
        assert self.process.stdout is not None
        self.child = int(json.loads(self.process.stdout.readline())["child"])
        self.authority: dict[str, Any] = json.loads(self.state.read_text(encoding="utf-8"))

    @property
    def pids(self) -> tuple[int, int]:
        return self.process.pid, self.child

    def noted(self) -> list[str]:
        return self.events.read_text(encoding="utf-8").split()

    def orphan(self) -> int:
        lines = self.events.read_text(encoding="utf-8").splitlines()
        return int(next(line for line in lines if line.startswith("orphan ")).split()[1])

    def write(self, **changes: Any) -> None:
        self.state.write_text(json.dumps({**self.authority, **changes}), encoding="utf-8")

    def stop(self, *, nonce: str = NONCE, path: str | None = None, wait: float = 10.0,
             retire: bool = False, pids: tuple[int, ...] | None = None) -> StopVerdict:
        return _run(remote_stop_command(
            str(self.state) if path is None else path, "s1", nonce,
            pids=self.pids if pids is None else pids, wait_seconds=wait,
            retire_authority=retire,
        ))

    def kill(self) -> None:
        # Test cleanup only: the fixture owns this process group.
        if sys.platform != "win32":
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.process.pid, signal.SIGKILL)
        self.process.wait(timeout=10)
        _wait_dead(self.child)

    def close(self) -> None:
        if self.process.poll() is None:
            self.kill()
        if self.process.stdout is not None:
            self.process.stdout.close()


@pytest.fixture
def host_factory(tmp_path: Path) -> Iterator[Any]:
    started: list[_Host] = []

    def start(**kwargs: Any) -> _Host:
        launch = _Host(tmp_path, **kwargs)
        started.append(launch)
        return launch

    try:
        yield start
    finally:
        for launch in started:
            launch.close()


# ---------------------------------------------------------------------------
# The far side, run for real.
# ---------------------------------------------------------------------------


@linux_only
def test_stop_asks_the_host_and_confirms_its_session_is_empty(host_factory: Any) -> None:
    launch = host_factory()

    verdict = launch.stop()

    assert verdict == StopVerdict(True, "host exited", "kept")
    assert launch.noted() == ["attach", "terminate"]
    assert launch.process.wait(timeout=10) == 0
    assert not _alive(launch.child)
    assert launch.state.exists()


@linux_only
def test_a_session_member_outliving_the_host_stays_pending_on_every_retry(
    host_factory: Any,
) -> None:
    launch = host_factory(mode="orphan")

    first = launch.stop()
    orphan = launch.orphan()
    try:
        again = launch.stop()
        assert _alive(orphan), "the stop signals nothing itself"
    finally:
        os.kill(orphan, _SIGKILL)
    _wait_dead(orphan)

    assert (first.gone, first.reason) == (False, "session members outlived the host")
    assert (again.gone, again.reason) == (False, "session members outlived the host")
    assert launch.stop() == StopVerdict(True, "host exited", "kept")


@linux_only
def test_an_authority_naming_another_launch_is_never_asked_to_stop(host_factory: Any) -> None:
    launch = host_factory()

    verdict = launch.stop(nonce="another-launch")

    assert verdict == StopVerdict(False, "authority names a different launch", "kept")
    assert launch.noted() == []
    assert launch.process.poll() is None


@linux_only
@pytest.mark.parametrize(("mode", "reason", "events"), [
    # A refused ATTACH (a Host held by another front) is retried until the
    # deadline; TERMINATE is sent at most once.
    ("refuse", "host refused the stop request", {"refused"}),
    ("ignore", "host did not exit", {"attach", "terminate"}),
])
def test_a_host_that_does_not_stop_stays_pending(
    host_factory: Any, mode: str, reason: str, events: set[str],
) -> None:
    launch = host_factory(mode=mode)

    verdict = launch.stop(wait=1.0)

    assert verdict == StopVerdict(False, reason, "kept")
    assert set(launch.noted()) == events
    assert launch.noted().count("terminate") <= 1
    assert launch.process.poll() is None and _alive(launch.child)


@linux_only
def test_a_live_host_without_acp_lifetime_is_never_asked(host_factory: Any) -> None:
    launch = host_factory(lifetime="legacy")

    verdict = launch.stop()

    assert verdict == StopVerdict(False, "host lifetime is not acp", "kept")
    assert launch.noted() == []
    launch.kill()
    assert launch.stop() == StopVerdict(True, "host exited", "kept")


@linux_only
def test_retiring_a_stopped_launch_removes_exactly_its_authority(host_factory: Any) -> None:
    launch = host_factory()

    verdict = launch.stop(retire=True)

    assert verdict == StopVerdict(True, "host exited", "retired")
    assert not launch.state.exists()
    assert list(launch.state.parent.glob("host-s1.json*")) == []


@linux_only
def test_retiring_never_removes_a_replacement_published_meanwhile(host_factory: Any) -> None:
    launch = host_factory(mode="replace")

    verdict = launch.stop(retire=True)

    assert verdict == StopVerdict(True, "host exited", "superseded")
    assert json.loads(launch.state.read_text(encoding="utf-8"))["nonce"] == "replacement-launch"
    assert list(launch.state.parent.glob("host-s1.json.*")) == []


@linux_only
def test_an_unreadable_retired_authority_is_restored_and_pending(host_factory: Any) -> None:
    launch = host_factory(mode="garble")

    verdict = launch.stop(retire=True)

    assert verdict == StopVerdict(False, "authority retirement failed", "failed")
    assert launch.state.read_text(encoding="utf-8") == "{not json"


@linux_only
def test_without_an_authority_only_absent_pids_and_an_empty_session_are_gone(
    host_factory: Any,
) -> None:
    launch = host_factory()
    launch.state.unlink()

    present = launch.stop()
    unnamed = launch.stop(pids=())
    launch.kill()
    absent = launch.stop()
    retired = launch.stop(retire=True)

    assert present == StopVerdict(False, "a recorded pid is present without an authority", "kept")
    assert unnamed == StopVerdict(False, "authority absent", "kept")
    assert absent == StopVerdict(True, "host exited", "kept")
    assert retired == StopVerdict(True, "host exited", "absent")
    assert launch.noted() == []


@linux_only
def test_an_absence_only_check_names_no_host(host_factory: Any) -> None:
    launch = host_factory()

    live = _run(remote_stop_command("", "s1", "", pids=launch.pids))
    launch.kill()
    dead = _run(remote_stop_command("", "s1", "", pids=launch.pids))

    assert live == StopVerdict(False, "a recorded pid is present without an authority", "kept")
    assert dead == StopVerdict(True, "host exited", "kept")
    assert launch.noted() == []


@linux_only
def test_dead_roots_with_a_live_session_member_are_pending_until_a_reboot(
    host_factory: Any,
) -> None:
    launch = host_factory(mode="orphan")
    assert launch.stop().gone is False
    orphan = launch.orphan()
    try:
        boot = str(launch.authority["boot_id"])
        same_boot = _run(remote_stop_command("", "s1", "", pids=launch.pids, boot_id=boot))
        rebooted = _run(remote_stop_command("", "s1", "", pids=launch.pids, boot_id="earlier-boot"))
        assert _alive(orphan), "the absence-only check signals nothing"
    finally:
        os.kill(orphan, _SIGKILL)
    _wait_dead(orphan)

    assert same_boot == StopVerdict(False, "session members outlived the host", "kept")
    assert rebooted == StopVerdict(True, "far side rebooted", "kept")


@linux_only
def test_process_identity_decides_reuse_and_ambiguity(host_factory: Any) -> None:
    launch = host_factory()

    # The recorded Host pid names the child: a process that is neither the
    # recorded start time nor a session leader, so the recorded Host is gone.
    launch.write(host_pid=launch.child, host_start_ticks="1")
    reused = launch.stop()
    # The real Host under a different start time is a leader of that session.
    launch.write(host_start_ticks="1")
    ambiguous = launch.stop(wait=1.0)

    assert reused == StopVerdict(True, "host pid was reused", "kept")
    assert ambiguous == StopVerdict(False, "host identity is ambiguous", "kept")
    assert launch.noted() == []
    assert launch.process.poll() is None


@linux_only
def test_a_child_outliving_its_host_is_pending(host_factory: Any) -> None:
    launch = host_factory()
    gone = subprocess.Popen(["true"], creationflags=no_window_flags())
    gone.wait(timeout=10)

    launch.write(host_pid=gone.pid)
    verdict = launch.stop()

    assert verdict == StopVerdict(False, "child outlived its host", "kept")
    assert launch.noted() == []


@linux_only
@pytest.mark.parametrize(("changes", "reason"), [
    ({"boot_id": "an-earlier-boot"}, "far side rebooted"),
    ({"version": 1}, "authority version unsupported"),
    ({"session_id": "s2"}, "authority names a different launch"),
    ({"host_start_ticks": ""}, "authority lacks process identity"),
    ({"port": 0}, "authority lacks process identity"),
    ({"boot_id": ""}, "authority lacks process identity"),
])
def test_authority_contents_gate_the_stop(
    host_factory: Any, changes: dict[str, Any], reason: str,
) -> None:
    launch = host_factory()
    launch.write(**changes)

    verdict = launch.stop()

    assert (verdict.gone, verdict.reason) == (reason == "far side rebooted", reason)
    assert launch.noted() == []
    assert launch.process.poll() is None


@linux_only
def test_a_malformed_authority_is_pending(host_factory: Any) -> None:
    launch = host_factory()
    launch.state.write_text("[]", encoding="utf-8")

    assert launch.stop() == StopVerdict(False, "authority malformed", "kept")
    assert launch.noted() == []


# ---------------------------------------------------------------------------
# The command builder and the verdict parser.
# ---------------------------------------------------------------------------


def _arguments(command: str) -> dict[str, Any]:
    words = shlex.split(command)
    assert words[:4] == ["python3", "-I", "-S", "-c"]
    prefix = words[4].split("\n", 1)[0]
    assert prefix.startswith("ARGS = ")
    parsed: dict[str, Any] = json.loads(ast.literal_eval(prefix[len("ARGS = "):]))
    return parsed


def test_the_command_carries_only_the_nonce_digest() -> None:
    command = remote_stop_command(
        "/home/u/.agent-bridge/session-hosts/host-s1.json", "s1", "secret-nonce",
        pids=(900, 901), wait_seconds=5.0, retire_authority=True,
    )

    assert "secret-nonce" not in command
    assert _arguments(command) == {
        "marker": STOP_MARKER, "path": "/home/u/.agent-bridge/session-hosts/host-s1.json",
        "session_id": "s1", "nonce_sha256": hashlib.sha256(b"secret-nonce").hexdigest(),
        "pids": [900, 901], "wait": 5.0, "retire": True, "boot": "",
    }


@pytest.mark.parametrize(("args", "kwargs"), [
    (("relative/host.json", "s1", "n"), {}),
    (("/a/../host.json", "s1", "n"), {}),
    (("/state.json", "", "n"), {}),
    (("/state.json", "s1", ""), {}),
    (("/state.json", "s1", "n"), {"pids": (1,)}),
    (("/state.json", "s1", "n"), {"pids": (True,)}),
    (("/state.json", "s1", "n"), {"pids": (4_194_305,)}),
    (("/state.json", "s1", "n"), {"wait_seconds": 0.0}),
    (("/state.json", "s1", "n"), {"wait_seconds": 61.0}),
    (("", "s1", ""), {}),
    (("", "s1", ""), {"pids": (900,), "retire_authority": True}),
    (("", "s1", "n"), {"pids": (900,)}),
    (("", "s1", ""), {"pids": (900,), "boot_id": 7}),
])
def test_invalid_stop_arguments_raise_without_naming_values(
    args: tuple[str, str, str], kwargs: dict[str, Any],
) -> None:
    with pytest.raises(ValueError) as raised:
        remote_stop_command(*args, **kwargs)

    assert args[0] not in str(raised.value) or not args[0]


# ---------------------------------------------------------------------------
# The session census, under scripted interleavings.
# ---------------------------------------------------------------------------

_LEADER = 77
_MEMBER = ("S", str(_LEADER), ("5", "5"))
_ZOMBIE = ("Z", str(_LEADER), ("6", "6"))
_STRANGER = ("S", "1", ("7", "7"))
_VANISHED = None


def _census(scans: list[dict[int, Any] | None]) -> tuple[str, int]:
    """Run the far-side census over scripted scans of /proc.

    Each scan is the pids its listing shows, mapped to what reading each one
    then finds (``None``: it vanished first), or ``None`` for an unreadable
    listing. The last scan repeats. The namespace has no way to signal.
    """
    from agent_bridge.session_host import remote_stop

    taken: list[dict[int, Any]] = []

    def listdir(_path: str) -> list[str]:
        scan = scans[min(len(taken), len(scans) - 1)]
        if scan is None:
            taken.append({})
            raise OSError("listing denied")
        taken.append(scan)
        return ["self", "1", *(str(pid) for pid in scan)]

    def observe(pid: int) -> Any:
        return taken[-1][pid]

    namespace: dict[str, Any] = {
        "os": SimpleNamespace(listdir=listdir, getpid=lambda: 1),
        "time": SimpleNamespace(sleep=lambda _seconds: None),
        "observe": observe, "UNREADABLE": "unreadable", "DEAD": ("Z", "X"),
    }
    exec(remote_stop._CENSUS, namespace)
    return namespace["census"](_LEADER), len(taken)


@pytest.mark.parametrize(("scans", "expected"), [
    # A member forks and exits while the first scan runs: its parent vanished
    # mid-read, so the scan proves nothing and the next one finds the child.
    pytest.param([{10: _VANISHED}, {11: _MEMBER}], ("members", 2), id="fork-during-census"),
    pytest.param([{10: _VANISHED}, {11: _ZOMBIE}, {11: _ZOMBIE}], ("empty", 3),
                 id="forked-member-dies-before-the-rescan"),
    pytest.param([{11: _MEMBER}], ("members", 1), id="live-member"),
    pytest.param([{20: _STRANGER}], ("empty", 2), id="two-clean-scans"),
    pytest.param([{_LEADER: _ZOMBIE}], ("empty", 2), id="persistent-zombie-leader"),
    pytest.param([{}, {12: _ZOMBIE}, {12: _ZOMBIE}], ("empty", 3), id="new-zombie-then-stable"),
    pytest.param([{12: _ZOMBIE}, {}, {}], ("empty", 3), id="zombie-reaped-then-stable"),
    pytest.param([{10: _VANISHED}], ("unsettled", CENSUS_SCANS), id="vanishing-every-scan"),
    pytest.param([{10: _VANISHED} if attempt % 2 else {} for attempt in range(CENSUS_SCANS)],
                 ("unsettled", CENSUS_SCANS), id="unrelated-churn-every-other-scan"),
    pytest.param([{10: _VANISHED} if attempt % 2 else {} for attempt in range(CENSUS_SCANS - 2)]
                 + [{}], ("empty", CENSUS_SCANS), id="churn-settles-on-the-last-pair"),
    pytest.param([{12 + attempt % 2: _ZOMBIE} for attempt in range(CENSUS_SCANS)],
                 ("unsettled", CENSUS_SCANS), id="dead-set-never-settles"),
    pytest.param([None], ("unreadable", 1), id="listing-unreadable"),
    pytest.param([{}, None], ("unreadable", 2), id="listing-unreadable-on-rescan"),
    pytest.param([{10: "unreadable"}], ("unreadable", 1), id="pid-unreadable"),
])
def test_the_session_census_is_empty_only_after_two_agreeing_complete_scans(
    scans: list[dict[int, Any] | None], expected: tuple[str, int],
) -> None:
    assert _census(scans) == expected


# /proc/42/stat: the session is field 3 and the start time field 19 past the name.
_STAT = "42 (python) {state} 1 {leader} {leader} " + " ".join(["0"] * 15) + " 555 0 0"


def _observe(stat: Any, tasks: Any) -> Any:
    """Read pid 42 through the far-side ``observe`` over scripted /proc reads.

    ``stat`` and ``tasks`` are the stat text and task listing, or the
    exception reading each raises.
    """
    from agent_bridge.session_host import remote_stop

    class _Handle:
        def __init__(self, path: str) -> None:
            assert path == "/proc/42/stat"
            if isinstance(stat, BaseException):
                raise stat

        def __enter__(self) -> Any:
            return SimpleNamespace(read=lambda: stat.encode())

        def __exit__(self, *_exc: object) -> None:
            return None

    def listdir(path: str) -> list[str]:
        assert path == "/proc/42/task"
        if isinstance(tasks, BaseException):
            raise tasks
        return list(tasks)

    namespace: dict[str, Any] = {
        "open": lambda path, _mode: _Handle(path), "os": SimpleNamespace(listdir=listdir),
        "UNREADABLE": "unreadable", "DEAD": ("Z", "X"),
    }
    exec(remote_stop._OBSERVE, namespace)
    return namespace["observe"](42)


@pytest.mark.parametrize(("stat", "tasks", "expected"), [
    pytest.param(_STAT.format(state="S", leader=77), ["42", "43"], ("S", "77", ("555", "555")),
                 id="running-with-threads"),
    pytest.param(_STAT.format(state="Z", leader=77), ["42"], ("Z", "77", ("555", "555")),
                 id="zombie-alone"),
    pytest.param(_STAT.format(state="Z", leader=77), [], ("Z", "77", ("555", "555")),
                 id="zombie-empty-task-list"),
    pytest.param(_STAT.format(state="Z", leader=77), ["42", "43"],
                 ("threads", "77", ("555", "555")), id="zombie-leader-with-live-threads"),
    pytest.param(_STAT.format(state="X", leader=77), ["43"],
                 ("threads", "77", ("555", "555")), id="dead-leader-with-other-task"),
    pytest.param(_STAT.format(state="Z", leader=77), PermissionError("task list"), "unreadable",
                 id="task-list-unreadable"),
    pytest.param(_STAT.format(state="Z", leader=77), FileNotFoundError("task list"), None,
                 id="task-list-vanished"),
    pytest.param(FileNotFoundError("stat"), ["42"], None, id="stat-vanished"),
    pytest.param(PermissionError("stat"), ["42"], "unreadable", id="stat-unreadable"),
    pytest.param("42 (short) Z 1", ["42"], "unreadable", id="stat-truncated"),
])
def test_a_zombie_is_dead_only_once_no_other_thread_remains(
    stat: Any, tasks: Any, expected: Any,
) -> None:
    assert _observe(stat, tasks) == expected


# A launcher that leaves a session member whose leader thread has called
# pthread_exit(): the member reads as a zombie while a worker thread runs on.
_THREADED_MEMBER = r"""
import subprocess, sys
member = subprocess.Popen([sys.executable, "-c", '''
import ctypes, os, sys, threading, time
threading.Thread(target=time.sleep, args=(60,)).start()
print(os.getpid(), flush=True)
ctypes.CDLL(None).pthread_exit(None)
'''], stdout=subprocess.PIPE, text=True)
sys.stdout.write(member.stdout.readline())
sys.stdout.flush()
"""


def _task_count(pid: int) -> int:
    try:
        return len(os.listdir(f"/proc/{pid}/task"))
    except FileNotFoundError:
        return 0


@linux_only
def test_a_zombie_leader_with_live_threads_keeps_the_session_pending() -> None:
    launcher = subprocess.Popen(
        [sys.executable, "-c", _THREADED_MEMBER], stdout=subprocess.PIPE, text=True,
        start_new_session=True,
    )
    member = int(launcher.stdout.readline())  # type: ignore[union-attr]
    launcher.wait(timeout=10)
    try:
        deadline = time.monotonic() + 10
        while (_stat(member) or ["?"])[0] != "Z" and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (_stat(member) or ["?"])[0] == "Z" and _task_count(member) == 2
        session_pending = _run(remote_stop_command("", "s1", "", pids=(launcher.pid,)))
        member_pending = _run(remote_stop_command("", "s1", "", pids=(member,)))
    finally:
        os.kill(member, _SIGKILL)
    deadline = time.monotonic() + 10
    while _task_count(member) > 1 and time.monotonic() < deadline:
        time.sleep(0.05)
    gone = _run(remote_stop_command("", "s1", "", pids=(launcher.pid,)))

    assert session_pending == StopVerdict(False, "session members outlived the host", "kept")
    assert member_pending == StopVerdict(
        False, "a recorded pid is present without an authority", "kept",
    )
    assert gone == StopVerdict(True, "host exited", "kept")


def _output(state: str = "gone", reason: str = "host exited", authority: str = "kept") -> str:
    return STOP_MARKER + json.dumps({"state": state, "reason": reason, "authority": authority})


@pytest.mark.parametrize(("returncode", "output", "expected"), [
    (0, _output(), StopVerdict(True, "host exited", "kept")),
    (0, "login banner\n" + _output("gone", "far side rebooted", "retired") + "\n",
     StopVerdict(True, "far side rebooted", "retired")),
    (0, _output("pending", "host did not exit"), StopVerdict(False, "host did not exit")),
    (0, _output("pending") + "\n" + _output(), StopVerdict(True, "host exited")),
    (1, _output(), StopVerdict(False, "stop command failed")),
    (None, _output(), StopVerdict(False, "stop command failed")),
    (0, "", StopVerdict(False, "stop output missing")),
    (0, None, StopVerdict(False, "stop output missing")),
    (0, STOP_MARKER, StopVerdict(False, "stop output malformed")),
    (0, STOP_MARKER + "{", StopVerdict(False, "stop output malformed")),
    (0, STOP_MARKER + "[]", StopVerdict(False, "stop output malformed")),
    (0, _output("reaped"), StopVerdict(False, "stop output malformed")),
    (0, _output(reason="anything else"), StopVerdict(False, "stop output malformed")),
    (0, _output(authority="deleted"), StopVerdict(False, "stop output malformed")),
    (0, STOP_MARKER + json.dumps({"state": "gone", "reason": [], "authority": "kept"}),
     StopVerdict(False, "stop output malformed")),
    (0, STOP_MARKER + json.dumps({"state": "gone", "reason": "host exited", "authority": {}}),
     StopVerdict(False, "stop output malformed")),
    (0, STOP_MARKER + json.dumps({"state": ["gone"], "reason": "host exited", "authority": "kept"}),
     StopVerdict(False, "stop output malformed")),
])
def test_only_a_well_formed_gone_verdict_confirms(
    returncode: int | None, output: str | None, expected: StopVerdict,
) -> None:
    verdict = parse_stop_verdict(returncode, output)

    assert verdict == expected
    assert verdict.reason in REASONS


# ---------------------------------------------------------------------------
# The bridge side: stop and resync send a Host-owned stop.
# ---------------------------------------------------------------------------

_STATE_FILE = "/home/u/.agent-bridge/session-hosts/host-s1.json"


def _remote_record(**overrides: Any) -> Any:
    from agent_bridge.session_host.host_index import HostRecord

    fields: dict[str, Any] = {
        "session_id": "s1", "port": 4100, "host_pid": 900, "child_pid": 901,
        "boundary": "codespace", "endpoint": {"host_alias": "cs-one"},
        "state_file": _STATE_FILE, "nonce": NONCE,
    }
    return HostRecord(**{**fields, **overrides})


@pytest.fixture
def far_side(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    sent: dict[str, Any] = {
        "commands": [], "result": SimpleNamespace(exit_code=0, stdout=_output()),
    }

    async def exec_command(_host: str, command: str, **_kwargs: Any) -> Any:
        sent["commands"].append(command)
        return sent["result"]

    monkeypatch.setattr("ssh_manager.ConnectionManager", lambda: SimpleNamespace(
        ensure_connected=AsyncMock(), disconnect=AsyncMock(), exec_command=exec_command,
    ))
    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.ssh_config_from_endpoint",
        lambda endpoint: SimpleNamespace(host_alias="synthetic"),
    )
    return sent


@pytest.mark.asyncio
async def test_remote_reap_asks_the_records_own_host(
    session_manager: Any, far_side: dict[str, Any],
) -> None:
    released = MagicMock()
    session_manager._release_container_lock = released
    record = _remote_record()

    assert await session_manager._remote_reap(record, record.endpoint)

    command = far_side["commands"][0]
    assert NONCE not in command
    assert _arguments(command) == {
        "marker": STOP_MARKER, "path": _STATE_FILE, "session_id": "s1",
        "nonce_sha256": hashlib.sha256(NONCE.encode()).hexdigest(),
        "pids": [900, 901], "wait": 10.0, "retire": False, "boot": "",
    }
    released.assert_called_once_with("s1")


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    {"nonce": ""}, {"state_file": ""}, {"state_file": "~/.agent-bridge/session-hosts/host-s1.json"},
])
async def test_remote_reap_without_a_launch_name_only_checks_absence(
    session_manager: Any, far_side: dict[str, Any], overrides: dict[str, Any],
) -> None:
    record = _remote_record(**overrides)

    await session_manager._remote_reap(record, record.endpoint)

    arguments = _arguments(far_side["commands"][0])
    assert (arguments["path"], arguments["nonce_sha256"], arguments["retire"]) == ("", "", False)
    assert arguments["pids"] == [900, 901]


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [
    SimpleNamespace(exit_code=1, stdout=_output()),
    SimpleNamespace(exit_code=0, stdout=_output("pending", "session members outlived the host")),
    SimpleNamespace(exit_code=0, stdout="__REAPED__\n"),
    SimpleNamespace(exit_code=0, stdout=STOP_MARKER + "{"),
])
async def test_an_unconfirmed_remote_stop_retains_custody(
    session_manager: Any, far_side: dict[str, Any], result: Any,
) -> None:
    far_side["result"] = result
    released = MagicMock()
    session_manager._release_container_lock = released
    record = _remote_record()

    assert not await session_manager._remote_reap(record, record.endpoint)
    released.assert_not_called()


@pytest.fixture
def lock_removals(session_manager: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    removed: list[str] = []
    monkeypatch.setattr("agent_bridge.bridge_lock.remove_sync", removed.append)
    session_manager._kill_forward_sync = MagicMock()
    session_manager._release_container_lock = MagicMock()
    return removed


async def _settle_reaps(manager: Any) -> None:
    while manager._remote_reap_tasks:
        await asyncio.gather(*list(manager._remote_reap_tasks))


def _registered(manager: Any, **overrides: Any) -> Any:
    manager._host_index.register(_remote_record(**overrides))
    return manager._host_index.get("s1")


@pytest.mark.asyncio
@pytest.mark.parametrize(("result", "retired"), [
    (SimpleNamespace(exit_code=0, stdout=_output()), True),
    (SimpleNamespace(exit_code=0, stdout=_output("pending", "session census unsettled")), False),
    (SimpleNamespace(exit_code=1, stdout=""), False),
])
async def test_a_scheduled_reap_retires_the_record_only_once_the_launch_is_gone(
    session_manager: Any, far_side: dict[str, Any], lock_removals: list[str],
    result: Any, retired: bool,
) -> None:
    far_side["result"] = result
    record = _registered(session_manager)

    session_manager._reap_host_record(record, "scheduled reap")
    assert session_manager._host_index.get("s1") == record
    await _settle_reaps(session_manager)

    assert (session_manager._host_index.get("s1") is None) == retired
    assert lock_removals == []  # a remote launch never writes a bridge-lock
    # A retained record is retried by a later pass; one stop is in flight at a time.
    session_manager._reap_host_record(record, "first retry")
    session_manager._reap_host_record(record, "second retry")
    await _settle_reaps(session_manager)
    assert len(far_side["commands"]) == 2


@pytest.mark.asyncio
async def test_a_confirmed_reap_never_removes_a_replacement_launch(
    session_manager: Any, far_side: dict[str, Any], lock_removals: list[str],
) -> None:
    record = _registered(session_manager)
    session_manager._reap_host_record(record, "superseded launch")
    replacement = _registered(session_manager, nonce="replacement", host_pid=902, child_pid=903)

    await _settle_reaps(session_manager)

    assert session_manager._host_index.get("s1") == replacement
    assert lock_removals == []


@pytest.mark.asyncio
async def test_a_reap_without_a_running_loop_retains_the_record(
    session_manager: Any, far_side: dict[str, Any], lock_removals: list[str],
) -> None:
    record = _registered(session_manager)

    await asyncio.to_thread(session_manager._reap_host_record, record, "no loop")

    assert session_manager._host_index.get("s1") == record
    assert far_side["commands"] == [] and lock_removals == []
    # The retirement intent survives: the next heartbeat starts the stop.
    assert session_manager.heartbeat_work_pending()
    assert await session_manager.retry_remote_retirements() == 1
    await _settle_reaps(session_manager)
    assert session_manager._host_index.get("s1") is None
    assert len(session_manager._remote_retirements) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("result", "retired"), [
    (SimpleNamespace(exit_code=0, stdout=_output()), True),
    (SimpleNamespace(exit_code=0, stdout=_output("pending", "session members outlived the host")),
     False),
])
async def test_an_observed_far_side_exit_keeps_the_record_until_the_stop_confirms(
    session_manager: Any, far_side: dict[str, Any], lock_removals: list[str],
    result: Any, retired: bool,
) -> None:
    from agent_bridge.session_status import SessionStatus
    from agent_bridge.spawn_target import SpawnTarget
    from agent_bridge.session_manager import Session

    far_side["result"] = result
    record = _registered(session_manager)
    client: Any = SimpleNamespace(host_child_exit_code=3, shutdown=AsyncMock())
    session = Session("s1", "far-side", SpawnTarget(type="local", cwd="."))
    session.client = client
    session_manager._sessions["s1"] = session
    session_manager._db = MagicMock()
    session_manager._db.retained_recovery_held.return_value = False

    await session_manager._settle_exited_host_client(session, record, client)
    assert session.status == SessionStatus.STOPPED
    assert session_manager._host_index.get("s1") == record
    await _settle_reaps(session_manager)

    assert (session_manager._host_index.get("s1") is None) == retired


_PENDING = SimpleNamespace(exit_code=0, stdout=_output("pending", "session census unsettled"))


async def _orphan_pending_stop(manager: Any, far_side: dict[str, Any]) -> tuple[Any, Any]:
    """Startup's "no adoptable session" reap of an orphan whose first stop is pending."""
    far_side["result"] = _PENDING
    record = _registered(manager)
    manager._reap_host_record(record, "no adoptable session")
    await _settle_reaps(manager)
    book = manager._remote_retirements
    assert (book._entries["s1"].rec, book._entries["s1"].attempts) == (record, 1)
    assert manager._host_index.get("s1") == record
    assert not manager.heartbeat_work_pending()  # backed off; no session owns it
    return record, book


@pytest.mark.asyncio
async def test_the_heartbeat_retries_a_pending_orphan_stop_until_it_retires_that_record(
    session_manager: Any, far_side: dict[str, Any], lock_removals: list[str],
) -> None:
    _record, book = await _orphan_pending_stop(session_manager, far_side)

    book._entries["s1"].due = 0.0
    assert session_manager.heartbeat_work_pending()
    far_side["result"] = SimpleNamespace(exit_code=0, stdout=_output())
    assert await session_manager.retry_remote_retirements() == 1
    await _settle_reaps(session_manager)

    assert session_manager._host_index.get("s1") is None
    assert len(book) == 0 and not session_manager.heartbeat_work_pending()
    assert len(far_side["commands"]) == 2 and lock_removals == []


@pytest.mark.asyncio
async def test_a_retry_never_stops_a_replacement_launch(
    session_manager: Any, far_side: dict[str, Any], lock_removals: list[str],
) -> None:
    _record, book = await _orphan_pending_stop(session_manager, far_side)
    replacement = _registered(session_manager, nonce="replacement", host_pid=902, child_pid=903)

    book._entries["s1"].due = 0.0
    assert await session_manager.retry_remote_retirements() == 0

    assert len(book) == 0
    assert session_manager._host_index.get("s1") == replacement
    assert len(far_side["commands"]) == 1


@pytest.mark.asyncio
async def test_retries_stop_at_the_attempt_cap_and_keep_the_durable_record(
    session_manager: Any, far_side: dict[str, Any], lock_removals: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import session_host_retirement as retirement

    warned = MagicMock()
    # The retirement module logs through the shared "agent-bridge" logger.
    monkeypatch.setattr(logging.getLogger("agent-bridge"), "warning", warned)
    record, book = await _orphan_pending_stop(session_manager, far_side)
    backoff = []
    for _ in range(retirement._RETRY_ATTEMPTS - 1):
        entry = book._entries["s1"]
        backoff.append(entry.due - time.monotonic())
        entry.due = 0.0
        assert await session_manager.retry_remote_retirements() == 1
        await _settle_reaps(session_manager)

    assert [round(delay / 30) for delay in backoff] == [1, 2, 4, 8, 16]
    assert len(book) == 0 and not session_manager.heartbeat_work_pending()
    abandoned = [call.args[1:] for call in warned.call_args_list if "unconfirmed" in call.args[0]]
    assert abandoned == [("s1", retirement._RETRY_ATTEMPTS)]
    assert session_manager._host_index.get("s1") == record  # for the next startup reap
    assert len(far_side["commands"]) == retirement._RETRY_ATTEMPTS


@pytest.mark.asyncio
async def test_a_local_exit_clears_the_bridge_lock_after_releasing_the_index_lock(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_remote_driver.session_host import osutil

    from agent_bridge.session_manager import Session
    from agent_bridge.session_status import SessionStatus
    from agent_bridge.spawn_target import SpawnTarget

    killed: list[int] = []
    monkeypatch.setattr(osutil, "kill_pid", lambda pid, force=False: killed.append(pid))
    monkeypatch.setattr(osutil, "reap_zombie", lambda _pid: None)
    index = session_manager._host_index
    held: list[bool] = []
    locked_index = index._locked_index

    @contextlib.contextmanager
    def tracked(**kwargs: Any) -> Iterator[None]:
        with locked_index(**kwargs):
            held.append(True)
            try:
                yield
            finally:
                held.pop()

    monkeypatch.setattr(index, "_locked_index", tracked)
    removals: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        "agent_bridge.bridge_lock.remove_sync", lambda sid: removals.append((sid, bool(held))),
    )
    record = _registered(session_manager, boundary="local", endpoint={}, state_file="", nonce="")
    client: Any = SimpleNamespace(host_child_exit_code=3, shutdown=AsyncMock())
    session = Session("s1", "local-exit", SpawnTarget(type="local", cwd="."))
    session.client = client
    session_manager._sessions["s1"] = session
    session_manager._db = MagicMock()
    session_manager._db.retained_recovery_held.return_value = False

    await session_manager._settle_exited_host_client(session, record, client)

    assert session.status == SessionStatus.STOPPED
    assert index.get("s1") is None and killed == [901, 900]
    assert removals == [("s1", False)]

