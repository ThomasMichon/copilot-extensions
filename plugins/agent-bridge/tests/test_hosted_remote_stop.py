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
import os
import shlex
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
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

# Nested deeply enough to exhaust the JSON decoder's recursion budget while
# staying under the 65536-byte authority cap.
_DEEP = "[" * 32000 + "]" * 32000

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


def _retires(script: str) -> bool:
    """Whether a stop script was built to retire the authority."""
    first = script.split("\n", 1)[0]
    assert first.startswith("ARGS = ")
    return bool(json.loads(ast.literal_eval(first[len("ARGS = "):]))["retire"])


def _run(command: str) -> StopVerdict:
    words = shlex.split(command)
    assert words[:4] == ["python3", "-I", "-S", "-c"]
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", words[4]],
        capture_output=True, text=True, timeout=90, creationflags=no_window_flags(),
    )
    return parse_stop_verdict(result.returncode, result.stdout, retire=_retires(words[4]))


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
@pytest.mark.parametrize("dangling", [False, True], ids=["to-the-record", "dangling"])
def test_a_symlinked_authority_is_never_followed(
    host_factory: Any, tmp_path: Path, dangling: bool,
) -> None:
    # A link at the authority entry is unreadable, never this launch's record
    # and never "absent": nothing is signalled and the link stays in place.
    launch = host_factory()
    elsewhere = tmp_path / "elsewhere.json"
    if not dangling:
        elsewhere.write_text(launch.state.read_text(encoding="utf-8"), encoding="utf-8")
    launch.state.unlink()
    launch.state.symlink_to(elsewhere)

    verdict = launch.stop(retire=True)

    assert verdict == StopVerdict(False, "authority unreadable", "kept")
    assert launch.noted() == []
    assert launch.process.poll() is None
    assert launch.state.is_symlink()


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
@pytest.mark.parametrize("content", [
    "[]", _DEEP, '{"session_id": "s2", "session_id": "s1"}', '{"session_id": "s1", "port": NaN}',
], ids=["not-an-object", "deeply-nested", "repeated-name", "non-finite"])
def test_a_malformed_authority_is_pending(host_factory: Any, content: str) -> None:
    launch = host_factory()
    launch.state.write_text(content, encoding="utf-8")

    assert launch.stop() == StopVerdict(False, "authority malformed", "kept")
    assert launch.noted() == []


@linux_only
@pytest.mark.parametrize("retire", [False, True])
def test_an_unreachable_authority_directory_is_never_absent(
    host_factory: Any, tmp_path: Path, retire: bool,
) -> None:
    # A dangling link on the way to the authority is not a missing file: the
    # stop stays pending and never retires or confirms the launch gone.
    launch = host_factory()
    launch.kill()
    hosts = tmp_path / "hosts"
    hosts.symlink_to(tmp_path / "unmounted")

    verdict = launch.stop(path=str(hosts / "host-s1.json"), retire=retire)

    assert verdict == StopVerdict(False, "authority unreadable", "kept")
    assert launch.noted() == []


class _StepHook:
    """``os`` for the far-side retirement: for each ``step`` (an ``os``
    function name) runs its ``change`` once, just before that step's
    ``call``-th call."""

    def __init__(self, hooks: dict[str, tuple[int, Any]]) -> None:
        self._hooks = dict(hooks)

    def __getattr__(self, name: str) -> Any:
        target = getattr(os, name)
        if name not in self._hooks:
            return target

        def hooked(*args: Any, **kwargs: Any) -> Any:
            if name in self._hooks:
                call, change = self._hooks[name]
                if call == 1:
                    del self._hooks[name]
                    change()
                else:
                    self._hooks[name] = (call - 1, change)
            return target(*args, **kwargs)

        return hooked


def _retire_after_read(
    name: Path, step: str, change: Any, call: int = 1,
    then: tuple[str, Any] | None = None,
) -> str:
    """Read the authority as the stop does, then retire it with ``change``
    made just before the retirement's ``step`` (and ``then``'s change just
    before its first step)."""
    from agent_bridge.session_host import remote_stop
    from agent_bridge.session_host.authority_read import LOAD_SNIPPET

    tree = ast.parse(remote_stop._SCRIPT)
    source = next(
        ast.get_source_segment(remote_stop._SCRIPT, node)
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "retire_authority"
    )
    namespace: dict[str, Any] = {
        "os": os, "stat": stat, "json": json,
        "names_launch": lambda record: record.get("nonce") == NONCE,
    }
    exec(LOAD_SNIPPET + (source or ""), namespace)
    fd, parent, leaf, problem = namespace["open_authority_dir"](str(name))
    assert fd is not None, problem
    try:
        record, problem, _text = namespace["load_at"](fd, parent, leaf)
        assert (record, problem) == ({"nonce": NONCE}, "")
        namespace.update(
            authority_fd=fd, parent=parent, leaf=leaf,
            os=_StepHook({step: (call, change), **({then[0]: (1, then[1])} if then else {})}),
        )
        return cast("str", namespace["retire_authority"]())
    finally:
        os.close(fd)


_OURS = json.dumps({"nonce": NONCE})
_THEIRS = json.dumps({"nonce": "replacement"})


@linux_only
@pytest.mark.parametrize("step", ["lstat", "rename"])
@pytest.mark.parametrize("change", [
    "entry-removed", "directory-replaced", "directory-removed", "link-redirected",
    "link-dangling", "entry-symlink", "entry-directory", "unchanged",
])
def test_retirement_acts_only_in_the_directory_it_read(
    tmp_path: Path, step: str, change: str,
) -> None:
    # The record was read through an open directory; the directory or entry
    # then changes before retirement acts. Every step is relative to the
    # directory read, and nothing is reported done unless the path still
    # names it: a replacement directory's record is never touched, and no
    # retired entry is left stranded under a temporary name.
    real = tmp_path / "real"
    real.mkdir()
    (real / "host-s1.json").write_text(_OURS)
    hosts = tmp_path / "hosts"
    hosts.symlink_to(real)
    name = hosts / "host-s1.json"

    def apply() -> None:
        if change == "entry-removed":
            (real / "host-s1.json").unlink()
        elif change == "directory-replaced":
            hosts.unlink()
            hosts.mkdir()
            (hosts / "host-s1.json").write_text(_THEIRS)
        elif change == "directory-removed":
            hosts.unlink()
        elif change in ("link-redirected", "link-dangling"):
            other = tmp_path / ("other" if change == "link-redirected" else "unmounted")
            if change == "link-redirected":
                other.mkdir()
                (other / "host-s1.json").write_text(_THEIRS)
            (tmp_path / "next").symlink_to(other)
            (tmp_path / "next").replace(hosts)
        elif change == "entry-symlink":
            (tmp_path / "elsewhere.json").write_text(_OURS)
            (real / "host-s1.json").unlink()
            (real / "host-s1.json").symlink_to(tmp_path / "elsewhere.json")
        elif change == "entry-directory":
            (real / "host-s1.json").unlink()
            (real / "host-s1.json").mkdir()

    authority = _retire_after_read(name, step, apply)

    expected = {"entry-removed": "absent", "unchanged": "retired"}.get(change, "failed")
    assert authority == expected
    # Nothing is stranded under a temporary name in either directory.
    for directory in (real, tmp_path / "other", tmp_path / "hosts"):
        if directory.is_dir():
            assert [entry.name for entry in directory.iterdir() if ".retired-" in entry.name] == []
    if change in ("directory-replaced", "link-redirected"):
        # The current path's record (another launch's) is intact and the
        # directory read still holds this launch's record.
        assert name.read_text() == _THEIRS
        assert (real / "host-s1.json").read_text() == _OURS
    if change == "directory-removed":
        assert (real / "host-s1.json").read_text() == _OURS
    if change == "entry-symlink":
        # The swapped-in link is put back as itself, never as its target.
        assert (real / "host-s1.json").is_symlink()
        assert os.readlink(real / "host-s1.json") == str(tmp_path / "elsewhere.json")
    if change == "entry-directory":
        assert (real / "host-s1.json").is_dir()


@linux_only
def test_retirement_restores_another_launchs_record_in_place(tmp_path: Path) -> None:
    # The entry was replaced by another launch's record after the read: the
    # retirement captures it, sees it is not this launch's and links it back.
    (tmp_path / "hosts").mkdir()
    name = tmp_path / "hosts" / "host-s1.json"
    name.write_text(_OURS)

    def replace() -> None:
        name.write_text(_THEIRS)

    assert _retire_after_read(name, "rename", replace) == "superseded"
    assert name.read_text() == _THEIRS
    assert [entry.name for entry in (tmp_path / "hosts").iterdir()] == ["host-s1.json"]


@linux_only
def test_retirement_never_reports_its_own_restored_record_superseded(tmp_path: Path) -> None:
    # This launch's record is captured, but the directory check after the
    # capture fails for a moment (a home link being re-created): the record
    # is put back, and the path names the directory again by the end. The
    # record at the path is still this launch's, so nothing was superseded.
    (tmp_path / "hosts").mkdir()
    name = tmp_path / "hosts" / "host-s1.json"
    name.write_text(_OURS)

    def lookup_fails() -> None:
        raise FileNotFoundError(2, "No such file or directory")

    # The second directory check is the one after the capture.
    assert _retire_after_read(name, "stat", lookup_fails, call=2) == "failed"
    assert name.read_text() == _OURS
    assert [entry.name for entry in (tmp_path / "hosts").iterdir()] == ["host-s1.json"]


@linux_only
def test_an_unlinkable_retired_entry_never_replaces_a_newer_record(tmp_path: Path) -> None:
    # Another launch's record was captured, so it is to be put back; the
    # link fails for a reason other than an existing entry, and a newer
    # record has taken the path by then. The retired entry stays under its
    # temporary name rather than being renamed over the newer record.
    (tmp_path / "hosts").mkdir()
    name = tmp_path / "hosts" / "host-s1.json"
    name.write_text(_OURS)
    newer = json.dumps({"nonce": "newer"})

    def replace() -> None:
        name.write_text(_THEIRS)

    def newer_then_refuse() -> None:
        name.write_text(newer)
        raise PermissionError(1, "Operation not permitted")

    authority = _retire_after_read(name, "rename", replace, then=("link", newer_then_refuse))

    assert authority == "failed"
    assert name.read_text() == newer
    retired = [entry for entry in (tmp_path / "hosts").iterdir() if ".retired-" in entry.name]
    assert [entry.read_text() for entry in retired] == [_THEIRS]


@linux_only
def test_a_non_regular_authority_is_unreadable_without_blocking(host_factory: Any) -> None:
    # A FIFO at the authority entry neither blocks the stop waiting for a
    # writer nor reads as an empty or malformed record.
    if sys.platform == "win32":
        pytest.skip("POSIX FIFO required")
    launch = host_factory()
    launch.state.unlink()
    os.mkfifo(launch.state)

    assert launch.stop() == StopVerdict(False, "authority unreadable", "kept")
    assert launch.noted() == []
    assert launch.process.poll() is None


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
# Unrelated processes that took a listed pid: one started after the listing's
# tick, one within it. Neither is provably the process the listing saw.
_REUSED_PID = ("S", "1", ("150", "150"))
_SAME_TICK_PID = ("S", "1", ("100", "100"))


# The boot clock reads tick 100 before every listing (HZ 100, one second).
_MARK = 100
_HZ = 100


def _census(
    scans: list[dict[int, Any] | None], *, clock: Any = None, hz: Any = _HZ,
) -> tuple[str, int]:
    """Run the far-side census over scripted scans of /proc.

    Each scan is the pids its listing shows, mapped to what reading each one
    then finds (``None``: it vanished first), or ``None`` for an unreadable
    listing. The last scan repeats. The namespace has no way to signal.
    ``clock`` replaces ``time.clock_gettime_ns`` and ``hz`` what
    ``os.sysconf("SC_CLK_TCK")`` returns (either may be an exception).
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

    def raising(value: Any) -> Any:
        if isinstance(value, BaseException):
            raise value
        return value

    def clock_gettime_ns(clock_id: int) -> int:
        assert clock_id == 7
        if clock is not None:
            return int(raising(clock))
        return _MARK * 1_000_000_000 // _HZ

    namespace: dict[str, Any] = {
        "os": SimpleNamespace(
            listdir=listdir, getpid=lambda: 1, sysconf=lambda _name: raising(hz),
        ),
        "time": SimpleNamespace(
            sleep=lambda _seconds: None, clock_gettime_ns=clock_gettime_ns, CLOCK_BOOTTIME=7,
        ),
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
    pytest.param([{10: ("S", "1", ("bad", "bad"))}], ("unreadable", 1),
                 id="start-time-unreadable"),
    # A listed member exits and its pid is reused before it is read: the
    # replacement started no earlier than the listing, so the scan proves
    # nothing. Twice in a row (the member, then its child) must not settle.
    pytest.param([{10: _REUSED_PID}, {11: _REUSED_PID}, {12: _MEMBER}], ("members", 3),
                 id="pid-reused-mid-census-twice"),
    pytest.param([{10: _REUSED_PID}], ("unsettled", CENSUS_SCANS), id="pid-reused-every-scan"),
    pytest.param([{10: _SAME_TICK_PID}, {12: _MEMBER}], ("members", 2),
                 id="replacement-in-the-listing-tick"),
    pytest.param([{10: _REUSED_PID}, {20: _STRANGER}], ("empty", 3), id="reuse-then-settles"),
])
def test_the_session_census_is_empty_only_after_two_agreeing_complete_scans(
    scans: list[dict[int, Any] | None], expected: tuple[str, int],
) -> None:
    assert _census(scans) == expected


def _proc_line(
    options: str, mount_point: str = "/proc", fstype: str = "proc", root: str = "/",
) -> str:
    return f"25 1 0:22 {root} {mount_point} rw,nosuid shared:13 - {fstype} proc {options}"


_SYSFS = "24 1 0:21 / /sys rw shared:7 - sysfs sysfs rw"


_OWN_PID = 4242
_OWN_STATUS = ["Name:\tpython3", f"NSpid:\t{_OWN_PID}"]


def _settled(
    outcome: str, mountinfo: Any, *, euid: int = 1000, egid: int = 1000,
    groups: tuple[int, ...] = (1000,), status: Any = None,
) -> tuple[str, str]:
    """Turn a census outcome into a verdict through the far-side ``settled``.

    ``mountinfo`` and ``status`` are the lines ``/proc/self/mountinfo`` and
    ``/proc/self/status`` show (``status`` defaults to a single-namespace
    ``NSpid`` for this pid), or the exception reading each raises.
    """
    from agent_bridge.session_host import remote_stop

    files = {
        "/proc/self/mountinfo": mountinfo,
        "/proc/self/status": _OWN_STATUS if status is None else status,
    }

    class _Handle:
        def __init__(self, path: str) -> None:
            self.content = files[path]
            if isinstance(self.content, BaseException):
                raise self.content

        def __enter__(self) -> Any:
            return SimpleNamespace(read=lambda: "\n".join(self.content) + "\n")

        def __exit__(self, *_exc: object) -> None:
            return None

    namespace: dict[str, Any] = {
        "open": lambda path, encoding: _Handle(path),
        "os": SimpleNamespace(
            getpid=lambda: _OWN_PID, geteuid=lambda: euid, getegid=lambda: egid,
            getgroups=lambda: list(groups),
        ),
        "UNREADABLE": "unreadable",
    }
    exec(remote_stop._VERDICT, namespace)
    state, reason = namespace["settled"](outcome)
    return str(state), str(reason)


_GONE = ("gone", "host exited")
_FILTERED = ("pending", "process view filtered")
_UNREADABLE_VIEW = ("pending", "process evidence unreadable")


_ROOT: dict[str, Any] = {"euid": 0, "egid": 0, "groups": (0,)}
_BOOT_ID = "/proc/sys/kernel/random/boot_id"
_BINFMT = _proc_line("rw", mount_point="/proc/sys/fs/binfmt_misc", fstype="binfmt_misc")


@pytest.mark.parametrize(("mountinfo", "identity", "expected"), [
    pytest.param([_SYSFS, _proc_line("rw"), _BINFMT], {}, _GONE, id="no-hidepid"),
    pytest.param([_proc_line("rw,hidepid=0")], {}, _GONE, id="hidepid-0"),
    pytest.param([_proc_line("rw,hidepid=off")], {}, _GONE, id="hidepid-off"),
    pytest.param([_proc_line("rw,hidepid=2")], {}, _FILTERED, id="hidepid-2"),
    pytest.param([_proc_line("rw,hidepid=invisible")], {}, _FILTERED, id="hidepid-invisible"),
    pytest.param([_proc_line("rw,hidepid=1")], {}, _FILTERED, id="hidepid-1"),
    pytest.param([_proc_line("rw,hidepid=noaccess")], {}, _FILTERED, id="hidepid-noaccess"),
    pytest.param([_proc_line("rw,hidepid=4")], {}, _FILTERED, id="hidepid-4"),
    pytest.param([_proc_line("rw,hidepid=unknown")], {}, _FILTERED, id="unknown-mode"),
    # No exemption is trusted: root's view depends on CAP_SYS_PTRACE, the group
    # check is skipped by ptraceable, and the mount's gid is printed in the
    # initial user namespace, so a container's gid 0 may be a different group.
    pytest.param([_proc_line("rw,hidepid=2")], _ROOT, _FILTERED, id="root"),
    pytest.param([_proc_line("rw,hidepid=invisible")], _ROOT, _FILTERED,
                 id="mapped-container-gid-0-vs-default-gid"),
    pytest.param([_proc_line("rw,hidepid=2,gid=27")], {"egid": 27, "groups": (27,)},
                 _FILTERED, id="gid-member"),
    pytest.param([_proc_line("rw,hidepid=ptraceable,gid=27")], {"groups": (27,)},
                 _FILTERED, id="ptraceable-gid-member"),
    # mountinfo lists mounts by creation, not stacking: any filtered mount at
    # /proc filters the view, whichever is listed first.
    pytest.param([_proc_line("rw"), _proc_line("rw,hidepid=2")], {}, _FILTERED,
                 id="filtered-mount-listed-last"),
    pytest.param([_proc_line("rw,hidepid=2"), _proc_line("rw")], {}, _FILTERED,
                 id="top-filtered-mount-listed-first"),
    # Anything that can mask the listing or a pid is unreadable evidence.
    pytest.param([_proc_line("rw"), _proc_line("rw", fstype="tmpfs")], {}, _UNREADABLE_VIEW,
                 id="tmpfs-stacked-at-proc"),
    pytest.param([_proc_line("rw", fstype="tmpfs")], {}, _UNREADABLE_VIEW,
                 id="non-proc-at-proc"),
    pytest.param([_proc_line("rw"), _proc_line("rw", mount_point="/proc/77", fstype="tmpfs")],
                 {}, _UNREADABLE_VIEW, id="mount-over-a-pid"),
    pytest.param([_proc_line("rw"), _proc_line("rw", mount_point="/proc/77/stat",
                                               fstype="tmpfs")],
                 {}, _UNREADABLE_VIEW, id="mount-over-a-pid-file"),
    pytest.param([_proc_line("rw"), "garbled line"], {}, _UNREADABLE_VIEW, id="malformed-line"),
    # The boot id is read from /proc too: only proc may sit on its path.
    pytest.param([_proc_line("rw"), _proc_line("ro", mount_point="/proc/sys", root="/sys")],
                 {}, _GONE, id="proc-sys-read-only-rebind"),
    pytest.param([_proc_line("rw"), _proc_line("ro", mount_point=_BOOT_ID,
                                               root=_BOOT_ID[len("/proc"):])],
                 {}, _GONE, id="boot-id-read-only-rebind"),
    # A proc bind of another proc path still has type proc: its root gives it away.
    pytest.param([_proc_line("rw"), _proc_line("ro", mount_point=_BOOT_ID,
                                               root="/sys/kernel/random/uuid")],
                 {}, _UNREADABLE_VIEW, id="proc-uuid-bound-over-boot-id"),
    pytest.param([_proc_line("rw"), _proc_line("ro", mount_point="/proc/sys", root="/")],
                 {}, _UNREADABLE_VIEW, id="proc-root-bound-over-proc-sys"),
    pytest.param([_proc_line("rw", root="/sys")], {}, _UNREADABLE_VIEW,
                 id="proc-subtree-bound-at-proc"),
    pytest.param([_proc_line("rw"), _proc_line("rw", mount_point="/proc/77", root="/1")],
                 {}, _UNREADABLE_VIEW, id="proc-bound-over-a-pid"),
    pytest.param([_proc_line("rw"), _proc_line("rw", mount_point="/proc/sys", fstype="tmpfs")],
                 {}, _UNREADABLE_VIEW, id="tmpfs-over-proc-sys"),
    pytest.param([_proc_line("rw"), _proc_line("ro", mount_point=_BOOT_ID, fstype="tmpfs")],
                 {}, _UNREADABLE_VIEW, id="bind-over-boot-id"),
    # A container's masked paths hide neither pids nor the boot id.
    pytest.param([_proc_line("rw")] + [
        _proc_line("ro", mount_point=path, fstype="tmpfs")
        for path in ("/proc/kcore", "/proc/keys", "/proc/acpi", "/proc/scsi")
    ], {}, _GONE, id="container-masked-paths"),
    pytest.param([_proc_line("rw,hidepid=2", mount_point="/mnt/proc")], {}, _UNREADABLE_VIEW,
                 id="no-mount-at-proc"),
    pytest.param(PermissionError("mountinfo"), {}, _UNREADABLE_VIEW, id="mountinfo-unreadable"),
    # /proc must be this observer's pid namespace: NSpid is just its own pid.
    pytest.param([_proc_line("rw")], {"status": ["NSpid:\t9\t4242"]}, _UNREADABLE_VIEW,
                 id="proc-of-an-ancestor-pid-namespace"),
    pytest.param([_proc_line("rw")], {"status": ["NSpid:\t9"]}, _UNREADABLE_VIEW,
                 id="proc-of-another-pid-namespace"),
    pytest.param([_proc_line("rw")], {"status": ["Name:\tpython3"]}, _UNREADABLE_VIEW,
                 id="no-nspid"),
    pytest.param([_proc_line("rw")], {"status": PermissionError("status")}, _UNREADABLE_VIEW,
                 id="status-unreadable"),
])
def test_an_empty_census_is_gone_only_when_the_proc_view_hides_nothing(
    mountinfo: Any, identity: dict[str, Any], expected: tuple[str, str],
) -> None:
    assert _settled("empty", mountinfo, **identity) == expected


@pytest.mark.parametrize(("outcome", "expected"), [
    pytest.param("members", ("pending", "session members outlived the host"), id="members"),
    pytest.param("unsettled", ("pending", "session census unsettled"), id="unsettled"),
    pytest.param("unreadable", _UNREADABLE_VIEW, id="unreadable"),
])
def test_a_non_empty_census_stays_pending_whatever_the_view(
    outcome: str, expected: tuple[str, str],
) -> None:
    assert _settled(outcome, [_proc_line("rw")]) == expected
    assert _settled(outcome, [_proc_line("rw,hidepid=2")]) == expected


def test_a_member_hidden_by_hidepid_keeps_the_stop_pending() -> None:
    # A member that changed its uid is missing from a hidepid=2 listing, so the
    # census reads only an unrelated pid and comes back empty.
    outcome = _census([{20: _STRANGER}])
    assert outcome == ("empty", 2)

    assert _settled(outcome[0], [_proc_line("rw,hidepid=2")]) == _FILTERED
    assert _settled(outcome[0], [_proc_line("rw")]) == _GONE
    assert REASONS >= {_FILTERED[1], _UNREADABLE_VIEW[1], _GONE[1]}


def _decide(function: str, view: str, **facts: Any) -> Any:
    """Run the far side's ``assess`` or ``without_authority`` over scripted facts.

    The function is taken from the far-side script as written; ``view`` is
    what ``procfs_view()`` reports and ``facts`` bind the script's globals.
    """
    from agent_bridge.session_host import remote_stop

    tree = ast.parse(remote_stop._SCRIPT)
    source = next(
        ast.get_source_segment(remote_stop._SCRIPT, node)
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == function
    )
    namespace: dict[str, Any] = {"UNREADABLE": "unreadable", "DEAD": ("Z", "X")}
    exec(remote_stop._VERDICT, namespace)
    namespace.update(facts, procfs_view=lambda: view)
    exec(source or "", namespace)
    return namespace[function]()


_REUSED = {
    "current_boot": lambda: "boot-1", "boot_id": "boot-1", "host_pid": 77,
    "host_ticks": "555", "child_pid": 78, "child_ticks": "556",
    "observe": lambda pid: ("S", "1", ("999", "999")) if pid == 77 else None,
}
_REBOOTED = dict(_REUSED, current_boot=lambda: "boot-2")
_LIVE = dict(_REUSED, observe=lambda pid: ("S", str(pid), ("555", "555")))
_ABSENT_REBOOTED = {
    "recorded_pids": [77], "recorded_boot": "boot-1", "current_boot": lambda: "boot-2",
}


@pytest.mark.parametrize(("function", "facts", "reason"), [
    pytest.param("assess", _REUSED, "host pid was reused", id="assess-pid-reused"),
    pytest.param("assess", _REBOOTED, "far side rebooted", id="assess-rebooted"),
    pytest.param("without_authority", _ABSENT_REBOOTED, "far side rebooted",
                 id="without-authority-rebooted"),
])
@pytest.mark.parametrize(("view", "expected"), [
    pytest.param("full", None, id="full"),
    pytest.param("filtered", _FILTERED, id="filtered"),
    pytest.param("unreadable", _UNREADABLE_VIEW, id="foreign-or-masked"),
])
def test_every_gone_verdict_requires_the_observers_own_complete_proc(
    function: str, facts: dict[str, Any], reason: str, view: str, expected: Any,
) -> None:
    assert _decide(function, view, **facts) == (expected or ("gone", reason))


@pytest.mark.parametrize("view", ["full", "filtered", "unreadable"])
def test_a_live_host_is_still_asked_to_stop_whatever_the_view(view: str) -> None:
    assert _decide("assess", view, **_LIVE) == ("live", "")


@pytest.mark.parametrize(("clock", "hz"), [
    pytest.param(AttributeError("no CLOCK_BOOTTIME"), _HZ, id="no-boot-clock"),
    pytest.param(OSError("clock"), _HZ, id="clock-error"),
    pytest.param(None, ValueError("no SC_CLK_TCK"), id="no-tick-rate"),
    pytest.param(None, 0, id="zero-tick-rate"),
])
def test_a_census_without_a_boot_clock_is_unreadable(clock: Any, hz: Any) -> None:
    assert _census([{20: _STRANGER}], clock=clock, hz=hz) == ("unreadable", 0)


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
    (0, "login banner\n" + _output("gone", "far side rebooted") + "\n",
     StopVerdict(True, "far side rebooted", "kept")),
    (0, _output("pending", "host did not exit"), StopVerdict(False, "host did not exit")),
    # Only one standalone final line is a verdict: a second verdict, a marker
    # embedded in a diagnostic line or output after the verdict is unusable.
    (0, _output("pending") + "\n" + _output(), StopVerdict(False, "stop output malformed")),
    (0, _output() + "\n" + _output(), StopVerdict(False, "stop output malformed")),
    (0, "noise " + _output(), StopVerdict(False, "stop output malformed")),
    (0, "diagnostic " + _output() + "\n" + "{}", StopVerdict(False, "stop output malformed")),
    (0, _output() + "\ntrailing", StopVerdict(False, "stop output malformed")),
    (0, _output() + "\n\n", StopVerdict(False, "stop output malformed")),
    (1, _output(), StopVerdict(False, "stop command failed")),
    (None, _output(), StopVerdict(False, "stop command failed")),
    (0, "", StopVerdict(False, "stop output missing")),
    (0, None, StopVerdict(False, "stop output missing")),
    (0, STOP_MARKER, StopVerdict(False, "stop output malformed")),
    (0, STOP_MARKER + "{", StopVerdict(False, "stop output malformed")),
    (0, STOP_MARKER + "[]", StopVerdict(False, "stop output malformed")),
    pytest.param(0, STOP_MARKER + _DEEP, StopVerdict(False, "stop output malformed"),
                 id="deeply-nested"),
    (0, _output("reaped"), StopVerdict(False, "stop output malformed")),
    (0, _output(reason="anything else"), StopVerdict(False, "stop output malformed")),
    (0, _output(authority="deleted"), StopVerdict(False, "stop output malformed")),
    (0, STOP_MARKER + json.dumps({"state": "gone", "reason": [], "authority": "kept"}),
     StopVerdict(False, "stop output malformed")),
    (0, STOP_MARKER + json.dumps({"state": "gone", "reason": "host exited", "authority": {}}),
     StopVerdict(False, "stop output malformed")),
    (0, STOP_MARKER + json.dumps({"state": ["gone"], "reason": "host exited", "authority": "kept"}),
     StopVerdict(False, "stop output malformed")),
    # A repeated name is never resolved to whichever value came last.
    (0, STOP_MARKER + '{"state": "pending", "reason": "host exited", "authority": "kept", '
     '"state": "gone"}', StopVerdict(False, "stop output malformed")),
    (0, STOP_MARKER + '{"state": "gone", "reason": "host exited", "authority": "kept", '
     '"extra": {"a": 1, "a": 2}}', StopVerdict(False, "stop output malformed")),
    (0, STOP_MARKER + '{"state": "gone", "reason": "host exited", "authority": "kept", '
     '"n": NaN}', StopVerdict(False, "stop output malformed")),
])
def test_only_a_well_formed_gone_verdict_confirms(
    returncode: int | None, output: str | None, expected: StopVerdict,
) -> None:
    verdict = parse_stop_verdict(returncode, output, retire=False)

    assert verdict == expected
    assert verdict.reason in REASONS


# What the far-side script can report, written out independently of the
# parser's table. Only these reasons are positive evidence of exit.
_POSITIVE = ("host exited", "host pid was reused", "far side rebooted")
# Pending reasons the script reports with no authority file to act on ...
_WITHOUT_AUTHORITY = (
    "authority absent", "boot id unreadable", "process view filtered",
    "process evidence unreadable", "a recorded pid is present without an authority",
    "session members outlived the host", "session census unsettled",
)
# ... and with the launch's authority file present.
_WITH_AUTHORITY = (
    "authority unreadable", "authority malformed", "authority names a different launch",
    "authority version unsupported", "authority lacks process identity",
    "host lifetime is not acp", "host identity is ambiguous", "child outlived its host",
    "host port unreachable", "host refused the stop request", "host did not exit",
    "boot id unreadable", "process evidence unreadable", "process view filtered",
    "session members outlived the host", "session census unsettled",
)
_AUTHORITIES = ("kept", "retired", "absent", "superseded", "failed")


def _expected(retire: bool, state: str, authority: str, reason: str) -> bool:
    """Whether a request of this phase can produce ``(state, authority, reason)``."""
    if state == "gone":
        # A gone launch always carries a positive exit reason; a retiring
        # stop reports gone only once the authority no longer names it.
        allowed = ("retired", "absent", "superseded") if retire else ("kept",)
        return reason in _POSITIVE and authority in allowed
    if state != "pending":
        return False
    if not retire:
        return authority == "kept" and reason in _WITHOUT_AUTHORITY + _WITH_AUTHORITY
    if authority == "kept":
        return reason in _WITH_AUTHORITY
    if authority == "absent":
        return reason in _WITHOUT_AUTHORITY
    return authority == "failed" and reason == "authority retirement failed"


def test_each_phase_accepts_only_its_own_verdict_triples() -> None:
    mismatches: list[tuple[bool, str, str, str]] = []
    for retire in (False, True):
        for state in ("gone", "pending", "live"):
            for authority in _AUTHORITIES:
                for reason in sorted(REASONS):
                    verdict = parse_stop_verdict(
                        0, _output(state, reason, authority), retire=retire,
                    )
                    accepted = verdict != StopVerdict(False, "stop output malformed")
                    if accepted != _expected(retire, state, authority, reason):
                        mismatches.append((retire, state, authority, reason))
                    elif accepted:
                        assert verdict == StopVerdict(state == "gone", reason, authority)

    assert mismatches == []
    assert set(_POSITIVE + _WITHOUT_AUTHORITY + _WITH_AUTHORITY) <= REASONS


@pytest.mark.parametrize("retire", [False, True])
@pytest.mark.parametrize("reason", [
    "host did not exit", "host port unreachable", "host refused the stop request",
    "authority absent", "session census unsettled", "process view filtered",
    "authority retirement failed", "stop command failed", "stop output malformed",
])
def test_gone_without_a_positive_exit_reason_never_confirms(retire: bool, reason: str) -> None:
    authority = "retired" if retire else "kept"

    verdict = parse_stop_verdict(0, _output("gone", reason, authority), retire=retire)

    assert verdict == StopVerdict(False, "stop output malformed")


@pytest.mark.parametrize("retire", [False, True])
@pytest.mark.parametrize("reason", _POSITIVE)
def test_each_positive_exit_reason_confirms_gone(retire: bool, reason: str) -> None:
    authority = "absent" if retire else "kept"

    verdict = parse_stop_verdict(0, _output("gone", reason, authority), retire=retire)

    assert verdict == StopVerdict(True, reason, authority)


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

    async def exec_command(
        _host: str, command: str, *, raw_stdout: bool = False, **_kwargs: Any,
    ) -> Any:
        sent["commands"].append(command)
        result = sent["result"]
        # As ssh-manager does, stdout is trimmed unless asked for raw.
        return result if raw_stdout else SimpleNamespace(
            exit_code=result.exit_code, stdout=result.stdout.rstrip(),
        )

    monkeypatch.setattr("ssh_manager.ConnectionManager", lambda **_k: SimpleNamespace(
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
    # Only the caller's admitted retirement may release the launch's targets.
    released.assert_not_called()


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
    # Output after the verdict, even a blank line, is read untrimmed.
    SimpleNamespace(exit_code=0, stdout=_output() + "\n\n"),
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


@pytest.mark.asyncio
async def test_a_scheduled_reap_asks_the_host_and_never_sends_a_signal(
    session_manager: Any, far_side: dict[str, Any],
) -> None:
    session_manager._kill_forward_sync = MagicMock()
    record = _remote_record()

    session_manager._reap_host_record(record, "scheduled reap")
    await asyncio.gather(*list(session_manager._remote_reap_tasks))

    (command,) = far_side["commands"]
    assert _arguments(command)["nonce_sha256"] == hashlib.sha256(NONCE.encode()).hexdigest()
    assert "kill" not in command
