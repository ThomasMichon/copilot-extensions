"""Far-side v2 launch: one fork, a detached Host, a claim and one ready line."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import suppress
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, cast

import pytest

pytestmark = [
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("filesystem"),
    pytest.mark.effect("process"),
    pytest.mark.effect("network"),
    pytest.mark.contract("agent_remote_driver.session_host.launch_v2"),
]

if sys.platform != "linux":
    pytest.skip("the v2 far side is Linux-only", allow_module_level=True)

import fcntl  # POSIX-only: imported after the skip so Windows collection succeeds

from agent_remote_driver.session_host import entry, launch_v2, launch_v2_host, launcher, support
from agent_remote_driver.session_host import host_auth
from agent_remote_driver.session_host import host_registration as reg
from agent_remote_driver.session_host import protocol as proto
from agent_remote_driver.session_host import startup_admission


_SID = "sid-1"
_LAUNCH = "0123456789abcdef0123456789abcdef"
_OTHER = "fedcba9876543210fedcba9876543210"
_TOKEN = "b" * 32
_ECHO = "import sys\nfor line in sys.stdin:\n    sys.stdout.write(line)\n    sys.stdout.flush()\n"
_SCRUBBED = (launcher._ACQUISITION_ENV, startup_admission.CONTEXT_ENV, launch_v2.LAUNCH_ENV)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(path))
    return path


@pytest.fixture(scope="module")
def bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    # The current (non-legacy) export is the one that advertises v2.
    from agent_remote_driver.session_host.bundle import build_session_host_bundle

    path, _sha = build_session_host_bundle(dest_dir=str(tmp_path_factory.mktemp("bundles")))
    return path


def _session(home: Path, sid: str = _SID) -> Path:
    return home / ".agent-bridge" / "session-hosts" / "v2" / sid


# The receiving-policy context the bridge sends; the checkout's own files decide.
_POLICY_CONTEXT = json.dumps(
    {"schema": "agent-bridge.receiving-policy", "version": 1, "marketplaceId": ""},
    separators=(",", ":"),
)


def _workspace(tmp_path: Path, *, denied: bool = False) -> Path:
    """A checkout whose own policy file allows (silently) or denies hosting."""
    workspace = tmp_path / "workspace"
    (workspace / ".git").mkdir(parents=True)
    if denied:
        policy = workspace / ".copilot-extensions" / "agent-worktrees" / "config.yaml"
        policy.parent.mkdir(parents=True)
        policy.write_text("expose_agent: false\n", encoding="utf-8")
    return workspace


def _env(home: Path, **extra: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _SCRUBBED}
    return {**env, "HOME": str(home), **extra}


def _bundle_run(
    bundle: Path, home: Path, args: list[str], *, stdin: bytes = b"",
    shell_rc: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the bundle as the bridge's exec would, optionally through a shell rc file."""
    argv = [sys.executable, "-I", "-S", str(bundle), *args]
    env = _env(home)
    if shell_rc is not None:
        bash = shutil.which("bash")
        if bash is None:
            pytest.skip("bash is required for the startup-file cases")
        argv, env["BASH_ENV"] = [bash, "-c", 'exec "$@"', "bash", *argv], str(shell_rc)
    done = subprocess.run(
        argv, input=stdin, capture_output=True, env=env, timeout=60, start_new_session=True,
    )
    return subprocess.CompletedProcess(
        done.args, done.returncode, done.stdout.decode(), done.stderr.decode(),
    )


def _prepare(bundle: Path, home: Path) -> dict[str, Any]:
    done = _bundle_run(bundle, home, ["--prepare-launch", "--session", _SID])
    assert done.returncode == 0, done.stdout + done.stderr
    instance: dict[str, Any] = json.loads(done.stdout)["instance"]
    return instance


def _launch_args(instance: dict[str, Any], workspace: Path, launch_id: str = _LAUNCH,
                 **changes: str) -> list[str]:
    init_start = instance["init_start"]
    values = {
        "--session": _SID, "--launch-id": launch_id, "--boot-id": instance["boot_id"],
        "--pidns": instance["pidns"], "--dir-token": instance["dir_token"],
        "--init-start": "none" if init_start is None else str(init_start),
        "--cwd": str(workspace), "--repository-policy-context": _POLICY_CONTEXT, **changes,
    }
    args = ["--launch-v2"]
    for flag, value in values.items():
        args += [flag, value]
    return [*args, "--", sys.executable, "-c", _ECHO]


def _error(done: subprocess.CompletedProcess[str]) -> str:
    lines = done.stdout.splitlines()
    assert len(lines) == 1, done.stdout + done.stderr
    value = json.loads(lines[0])
    assert set(value) == {"contract", "version", "error"}
    assert value["contract"] == launch_v2.LAUNCH_ERROR and value["version"] == 2
    return str(value["error"])


def _ready(done: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    assert done.returncode == 0, done.stdout + done.stderr
    lines = [line for line in done.stdout.splitlines() if line.startswith(launch_v2.READY_PREFIX)]
    ready: dict[str, Any] = json.loads(lines[-1][len(launch_v2.READY_PREFIX):])
    return ready


def _stat_fields(pid: int) -> list[str] | None:
    try:
        data = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return data.rpartition(")")[2].split()


def _running(pid: int) -> bool:
    fields = _stat_fields(pid)
    return fields is not None and fields[0] not in ("Z", "X")


def _session_members(sid: int) -> list[int]:
    members = []
    for entry_name in os.listdir("/proc"):
        if entry_name.isdigit():
            fields = _stat_fields(int(entry_name))
            if fields is not None and fields[3] == str(sid):
                members.append(int(entry_name))
    return members


def _kill_pinned(
    pid: int, ticks: str, sid: int, *,
    sender: Callable[[int, int], None] = signal.pidfd_send_signal,
) -> bool:
    """SIGKILL ``pid`` only while it is still the process the census saw.

    The pidfd pins one process; the start ticks and session read after
    opening it prove the PID was not reused since the census.
    """
    try:
        pidfd = os.pidfd_open(pid)
    except ProcessLookupError:
        return False
    try:
        fields = _stat_fields(pid)
        if fields is None or fields[19] != ticks or fields[3] != str(sid):
            return False
        with suppress(ProcessLookupError):
            sender(pidfd, signal.SIGKILL)
        return True
    finally:
        os.close(pidfd)


def _kill_host(ready: dict[str, Any] | None) -> None:
    """SIGKILL the Host this test launched and every process in its session.

    Each process is signalled through a pidfd verified against its census
    identity, and nothing is signalled when the Host's PID now leads an
    unrelated session.
    """
    if ready is None:
        return
    host_pid, host_ticks = ready["host_pid"], str(ready["host_start_ticks"])
    leader = _stat_fields(host_pid)
    if leader is not None and leader[19] != host_ticks:
        return
    census = []
    for pid in _session_members(host_pid):
        fields = _stat_fields(pid)
        if fields is not None and int(fields[19]) >= int(host_ticks):
            census.append((pid, fields[19]))
    for pid, ticks in census:
        _kill_pinned(pid, ticks, host_pid)


def _wait_gone(pid: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _running(pid):
            return True
        time.sleep(0.05)
    return False


def _lock_free(path: Path) -> bool:
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def _secret() -> tuple[str, bytes]:
    key = secrets.token_hex(32)
    return key, (key + "\n").encode()


def _check_child(ready: dict[str, Any], key: str, snapshot: dict[str, Any]) -> None:
    """copilot runs in the Host's session and carries the launch id, not the key."""
    child = snapshot["child_pid"]
    assert child > 0 and child in _session_members(ready["host_sid"])
    environ = Path(f"/proc/{child}/environ").read_bytes()
    assert f"{launch_v2.LAUNCH_ENV}={_LAUNCH}".encode() in environ.split(b"\0")
    assert key.encode() not in environ


async def _inspect_and_terminate(
    ready: dict[str, Any], key: str, launch_id: str = _LAUNCH, *,
    before_stop: Callable[[dict[str, Any], str, dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], tuple[str, int]]:
    auth = host_auth.HostAuth(bytes.fromhex(key), _SID, launch_id)
    expected = host_auth.HostIdentity(
        ready["port"], ready["host_pid"], str(ready["host_start_ticks"]), ready["boot_id"],
    )
    reader, writer = await asyncio.open_connection("127.0.0.1", ready["port"])
    try:
        await host_auth.client_handshake(reader, writer, auth, expected, purpose="inspect")
        reply = await proto.read_message(reader)
    finally:
        writer.close()
    assert reply is not None and reply[0] == proto.MsgType.PONG
    snapshot: dict[str, Any] = json.loads(reply[1])
    if before_stop is not None:
        before_stop(ready, key, snapshot)
    reader, writer = await asyncio.open_connection("127.0.0.1", ready["port"])
    try:
        result = await asyncio.wait_for(
            host_auth.client_terminate(reader, writer, auth, expected), 30,
        )
    finally:
        writer.close()
    return snapshot, result


def _names(home: Path) -> set[str]:
    return set(os.listdir(_session(home)))


@pytest.mark.asyncio
async def test_launch_v2_host_outlives_launch_registers_and_drains(
    bundle: Path, home: Path, tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path)
    instance = _prepare(bundle, home)
    key, stdin = _secret()
    launched = None
    try:
        # run() returns only once every holder of the stdout pipe has closed
        # it, so neither the Host nor copilot kept the exec channel's stdio.
        done = _bundle_run(bundle, home, _launch_args(instance, workspace), stdin=stdin)
        ready = launched = _ready(done)
        host_pid = ready["host_pid"]
        assert done.stdout.count("\n") == 1
        assert set(ready) == {
            "contract", "version", "launch_id", "boot_id", "port",
            "host_pid", "host_start_ticks", "host_sid",
        }
        assert ready["contract"] == launch_v2.READY and ready["version"] == 2
        assert ready["launch_id"] == _LAUNCH and ready["boot_id"] == instance["boot_id"]
        assert ready["host_sid"] == host_pid == os.getsid(host_pid) == os.getpgid(host_pid)
        fields = _stat_fields(host_pid)
        assert fields is not None and int(fields[19]) == ready["host_start_ticks"]
        # The foreground has exited; the Host runs on in its own session,
        # holding none of the exec channel's stdio.
        assert _running(host_pid)
        for fd in (0, 1, 2):
            assert os.readlink(f"/proc/{host_pid}/fd/{fd}") == os.devnull
        assert key.encode() not in Path(f"/proc/{host_pid}/cmdline").read_bytes()

        assert _names(home) == {reg.DIR_TOKEN, reg.HOST_LOCK, f"{_LAUNCH}.claim", f"{_LAUNCH}.json"}
        assert not _lock_free(_session(home) / reg.HOST_LOCK)
        claim = reg.parse_claim((_session(home) / f"{_LAUNCH}.claim").read_bytes())
        assert claim is not None and claim["host_pid"] == host_pid
        assert claim["host_start_ticks"] == ready["host_start_ticks"]
        listed = _bundle_run(bundle, home, ["--list-registrations", "--session", _SID])
        hints = json.loads(listed.stdout)["hints"]
        assert [(hint["launch_id"], hint["port"]) for hint in hints] == [(_LAUNCH, ready["port"])]

        snapshot, result = await _inspect_and_terminate(ready, key, before_stop=_check_child)
        assert snapshot["launch_id"] == _LAUNCH and snapshot["host_pid"] == host_pid
        assert result == ("complete", 0)
        # drain_complete removed this launch's files; the dir token and lock stay.
        assert _wait_gone(host_pid)
        assert _names(home) == {reg.DIR_TOKEN, reg.HOST_LOCK}
        assert _lock_free(_session(home) / reg.HOST_LOCK)
    finally:
        _kill_host(launched)


def test_launch_v2_fenced_launch_never_starts(
    bundle: Path, home: Path, tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path)
    instance = _prepare(bundle, home)
    init_start = instance["init_start"]
    fence = _bundle_run(bundle, home, [
        "--fence-launch", "--session", _SID, "--launch-id", _LAUNCH, "--token", _TOKEN,
        "--boot-id", instance["boot_id"], "--pidns", instance["pidns"],
        "--dir-token", instance["dir_token"],
        "--init-start", "none" if init_start is None else str(init_start),
    ])
    assert fence.returncode == 0, fence.stdout + fence.stderr
    before = (_session(home) / f"{_LAUNCH}.claim").read_bytes()
    done = _bundle_run(bundle, home, _launch_args(instance, workspace), stdin=_secret()[1])
    assert done.returncode == 3 and _error(done) == "fenced"
    assert (_session(home) / f"{_LAUNCH}.claim").read_bytes() == before
    assert f"{_LAUNCH}.json" not in _names(home)
    assert _lock_free(_session(home) / reg.HOST_LOCK)


def test_launch_v2_busy_lock_reports_busy_without_claim(
    bundle: Path, home: Path, tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path)
    instance = _prepare(bundle, home)
    lock = os.open(_session(home) / reg.HOST_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done = _bundle_run(bundle, home, _launch_args(instance, workspace), stdin=_secret()[1])
    finally:
        os.close(lock)
    assert done.returncode == 4 and _error(done) == "busy"
    assert _names(home) == {reg.DIR_TOKEN, reg.HOST_LOCK}


def test_launch_v2_policy_refusal_precedes_lock_and_claim(
    bundle: Path, home: Path, tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path, denied=True)
    instance = _prepare(bundle, home)
    done = _bundle_run(bundle, home, _launch_args(instance, workspace), stdin=_secret()[1])
    assert done.returncode == 2 and _error(done) == "policy-refused"
    assert _names(home) == {reg.DIR_TOKEN}


@pytest.mark.asyncio
async def test_launch_v2_noisy_startup_file_keeps_last_ready_line(
    bundle: Path, home: Path, tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path)
    instance = _prepare(bundle, home)
    rc = tmp_path / "noisy-rc"
    forged = launch_v2.READY_PREFIX + json.dumps({"port": 1, "host_pid": 1})
    rc.write_text(f"echo welcome\necho '{forged}'\n", encoding="utf-8")
    key, stdin = _secret()
    launched = None
    try:
        done = _bundle_run(
            bundle, home, _launch_args(instance, workspace), stdin=stdin, shell_rc=rc,
        )
        assert done.stdout.splitlines()[:2] == ["welcome", forged]
        ready = launched = _ready(done)
        assert ready["port"] != 1 and ready["launch_id"] == _LAUNCH
        assert (await _inspect_and_terminate(ready, key))[1] == ("complete", 0)
    finally:
        _kill_host(launched)


def test_launch_v2_stdin_consuming_startup_file_fails_bad_secret(
    bundle: Path, home: Path, tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path)
    instance = _prepare(bundle, home)
    rc = tmp_path / "reading-rc"
    rc.write_text("read -r _ignored || true\n", encoding="utf-8")
    done = _bundle_run(
        bundle, home, _launch_args(instance, workspace), stdin=_secret()[1], shell_rc=rc,
    )
    assert done.returncode == 2 and _error(done) == "bad-secret"
    assert _names(home) == {reg.DIR_TOKEN}


# In-process: the foreground's refusals happen before it reads or forks.


def _prepared(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    assert reg.main(["--prepare-launch", "--session", _SID]) == 0
    instance: dict[str, Any] = json.loads(capsys.readouterr().out)["instance"]
    return instance


def _no_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("the launch read the secret or forked")

    monkeypatch.setattr(launch_v2, "read_secret", refuse)
    monkeypatch.setattr(launch_v2, "_fork_host", refuse)


def _foreground_args(instance: dict[str, Any], **changes: str) -> list[str]:
    return _launch_args(instance, Path("/"), **changes)[1:]


@pytest.mark.parametrize("change", ["boot", "init", "token", "pidns", "absent"])
def test_launch_v2_stale_instance_refuses_before_secret(
    change: str, home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    instance = _prepared(capsys)
    _no_launch(monkeypatch)
    init = instance["init_start"]
    stale = {
        "boot": {"--boot-id": "00000000-0000-4000-8000-000000000009"},
        "init": {"--init-start": str((init or 0) + 1)},
        "token": {"--dir-token": _TOKEN},
        "pidns": {"--pidns": "pid:[1]"},
        "absent": {"--session": "sid-2"},
    }[change]
    with pytest.raises(reg.RegistrationError) as raised:
        launch_v2.launch(_foreground_args(instance, **stale))
    assert raised.value.code == "instance-mismatch"
    assert not _session(home, "sid-2").exists()


def test_launch_v2_network_filesystem_refuses_before_lock_or_claim(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    instance = _prepared(capsys)
    _no_launch(monkeypatch)
    monkeypatch.setattr(reg, "_statfs_magic", lambda _fd: 0x6969)  # NFS_SUPER_MAGIC
    with pytest.raises(reg.RegistrationError) as raised:
        launch_v2.launch(_foreground_args(instance))
    assert raised.value.code == "unsupported-filesystem"
    assert _names(home) == {reg.DIR_TOKEN}


def test_acquire_refuses_without_subreaper_before_lock_and_claim(
    home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    # With no tree kill and no drain that can hold descendants, this refusal
    # is what keeps a v2 Host from leaving copilot's descendants behind.
    instance = _prepared(capsys)
    with reg.session_dir(_SID, create=False) as dirfd:
        assert dirfd is not None
        with pytest.raises(reg.RegistrationError) as raised:
            launch_v2_host._acquire(dirfd, _LAUNCH, instance, subreaper=lambda: False)
    assert raised.value.code == "no-subreaper"
    assert _names(home) == {reg.DIR_TOKEN}


def test_acquire_holds_lock_and_claims_then_busy_and_fenced(
    home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    instance = _prepared(capsys)
    with reg.session_dir(_SID, create=False) as dirfd:
        assert dirfd is not None
        held = launch_v2_host._acquire(dirfd, _LAUNCH, instance, subreaper=lambda: True)
        try:
            assert held.host_pid == os.getpid() and held.host_sid == os.getsid(0)
            claim = reg.parse_claim((_session(home) / f"{_LAUNCH}.claim").read_bytes())
            assert claim is not None and claim["host_start_ticks"] == held.host_start_ticks
            assert os.get_inheritable(held.lock) is False
            with pytest.raises(reg.RegistrationError) as busy:
                launch_v2_host._acquire(dirfd, _OTHER, instance, subreaper=lambda: True)
            assert busy.value.code == "busy"
            assert f"{_OTHER}.claim" not in _names(home)
        finally:
            os.close(held.lock)
        with pytest.raises(reg.RegistrationError) as fenced:
            launch_v2_host._acquire(dirfd, _LAUNCH, instance, subreaper=lambda: True)
        assert fenced.value.code == "fenced"
    # A fenced launch released the lock it took.
    assert _lock_free(_session(home) / reg.HOST_LOCK)


def test_admit_maps_policy_and_acquisition_refusals(monkeypatch: pytest.MonkeyPatch) -> None:
    request = launch_v2.parse_request(_foreground_args({
        "boot_id": "00000000-0000-4000-8000-000000000001", "pidns": "pid:[1]",
        "init_start": None, "dir_token": _TOKEN,
    }))
    calls: list[tuple[str | None, str | None]] = []
    monkeypatch.setattr(
        launch_v2_host, "_require_receiving_policy",
        lambda cwd, context: calls.append((cwd, context)),
    )
    monkeypatch.delenv(launcher._ACQUISITION_ENV, raising=False)
    launch_v2_host._admit(request)
    assert calls == [("/", _POLICY_CONTEXT)]
    monkeypatch.setenv(launcher._ACQUISITION_ENV, "1")
    with pytest.raises(reg.RegistrationError) as acquired:
        launch_v2_host._admit(request)
    assert acquired.value.code == "policy-refused"
    monkeypatch.delenv(launcher._ACQUISITION_ENV)

    def deny(cwd: str | None, context: str | None) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(launch_v2_host, "_require_receiving_policy", deny)
    with pytest.raises(reg.RegistrationError) as denied:
        launch_v2_host._admit(request)
    assert denied.value.code == "policy-refused"


_RECORDED = ["--boot-id", "00000000-0000-4000-8000-000000000001", "--pidns", "pid:[1]",
             "--init-start", "none", "--dir-token", _TOKEN]


@pytest.mark.parametrize("args", [
    ["--session", _SID, "--launch-id", _LAUNCH, *_RECORDED],
    ["--session", _SID, "--launch-id", _LAUNCH, *_RECORDED, "--"],
    ["--session", _SID, "--session", _SID, "--launch-id", _LAUNCH, *_RECORDED, "--", "x"],
    ["--session", _SID, "--launch-id", _LAUNCH, *_RECORDED, "--ws-port", "1", "--", "x"],
    ["--session", _SID, "--launch-id", _LAUNCH, *_RECORDED, "--state-file", "f", "--", "x"],
    ["--session", _SID, "--launch-id", _LAUNCH.upper(), *_RECORDED, "--", "x"],
    ["--session", _SID, "--launch-id", _LAUNCH, *_RECORDED, "--cw", "/", "--", "x"],
])
def test_parse_request_refuses_unsupported_arguments(args: list[str]) -> None:
    with pytest.raises(reg.RegistrationError) as raised:
        launch_v2.parse_request(args)
    assert raised.value.code == "bad-arguments"


def test_parse_request_keeps_child_argv_verbatim() -> None:
    child = ["copilot", "--", "--session", "x"]
    request = launch_v2.parse_request(
        ["--session", _SID, "--launch-id", _LAUNCH, *_RECORDED, "--cwd", "/w", "--", *child],
    )
    assert request.child_argv == child and request.cwd == "/w"
    assert request.recorded == {
        "boot_id": "00000000-0000-4000-8000-000000000001", "pidns": "pid:[1]",
        "init_start": None, "dir_token": _TOKEN,
    }


class _Pipe:
    """A pipe whose ends are closed once, by the test or at teardown."""

    def __init__(self) -> None:
        self.read_fd, self.write_fd = os.pipe()
        self._open = {self.read_fd, self.write_fd}

    def write(self, data: bytes, *, close: bool = True) -> None:
        os.write(self.write_fd, data)
        if close:
            self.closed(self.write_fd)

    def closed(self, fd: int, *, by_test: bool = True) -> None:
        if fd in self._open:
            self._open.discard(fd)
            if by_test:
                os.close(fd)

    def close_all(self) -> None:
        for fd in list(self._open):
            self.closed(fd)


@pytest.fixture
def pipe() -> Iterator[_Pipe]:
    value = _Pipe()
    try:
        yield value
    finally:
        value.close_all()


@pytest.mark.parametrize("data", [
    b"", b"a" * 64, b"A" * 64 + b"\n", b"a" * 63 + b"\n", b"a" * 64 + b"\n\n",
    b"a" * 65 + b"\n", b"g" * 64 + b"\n", b"a" * 200,
])
def test_read_secret_refuses_anything_but_one_hex_line(data: bytes, pipe: _Pipe) -> None:
    pipe.write(data)
    with pytest.raises(reg.RegistrationError) as raised:
        launch_v2.read_secret(pipe.read_fd, timeout=2)
    assert raised.value.code == "bad-secret"


def test_read_secret_times_out_without_eof(pipe: _Pipe) -> None:
    # A secret line alone is not enough: stdin must reach EOF in time.
    pipe.write(b"0f" * 32 + b"\n", close=False)
    with pytest.raises(reg.RegistrationError) as raised:
        launch_v2.read_secret(pipe.read_fd, timeout=0.2)
    assert raised.value.code == "bad-secret"


def test_read_secret_accepts_one_line_then_eof(pipe: _Pipe) -> None:
    pipe.write(b"0f" * 32 + b"\n")
    assert launch_v2.read_secret(pipe.read_fd, timeout=2) == "0f" * 32


@pytest.mark.parametrize(("data", "code"), [
    (b'{"error":"busy"}\n', "busy"),
    (b'{"error":"no-subreaper"}\n', "no-subreaper"),
    (b'{"error":"Not A Code"}\n', "host-failed"),
    (b'{"error":"busy","port":1}\n', "host-failed"),
    (b'{"port":1,"host_pid":2,"host_start_ticks":3}\n', "host-failed"),
    (b'{"port":1,"host_pid":2,"host_start_ticks":3,"host_sid":true}\n', "host-failed"),
    (b'{"port":0,"host_pid":2,"host_start_ticks":3,"host_sid":2}\n', "host-failed"),
    (b'{"port":1,"host_pid":2,"host_start_ticks":3,"host_sid":2', "host-failed"),
    (b"", "host-failed"),
    (b"x" * (launch_v2.MAX_REPLY_BYTES + 1), "host-failed"),
])
def test_read_reply_accepts_only_the_reply_or_a_code(data: bytes, code: str, pipe: _Pipe) -> None:
    pipe.write(data)
    with pytest.raises(reg.RegistrationError) as raised:
        launch_v2._read_reply(pipe.read_fd, 2)
    assert raised.value.code == code


def test_read_reply_times_out_and_parses_a_good_reply(pipe: _Pipe) -> None:
    with pytest.raises(reg.RegistrationError) as raised:
        launch_v2._read_reply(pipe.read_fd, 0.1)
    assert raised.value.code == "ready-timeout"
    reply = {"port": 1, "host_pid": 2, "host_start_ticks": 3, "host_sid": 2}
    pipe.write(json.dumps(reply).encode() + b"\n", close=False)
    assert launch_v2._read_reply(pipe.read_fd, 2) == reply


@pytest.mark.parametrize(("code", "status"), [
    ("fenced", 3), ("busy", 4), ("bad-secret", 2), ("instance-mismatch", 2),
])
def test_main_prints_one_error_line_with_its_exit_code(
    code: str, status: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(_argv: object) -> dict[str, object]:
        raise reg.RegistrationError(code)

    monkeypatch.setattr(launch_v2, "launch", fail)
    assert launch_v2.main([]) == status
    assert capsys.readouterr().out == json.dumps(
        {"contract": launch_v2.LAUNCH_ERROR, "error": code, "version": 2},
        sort_keys=True, separators=(",", ":"),
    ) + "\n"


def test_main_prints_the_ready_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(launch_v2, "launch", lambda _argv: {"contract": launch_v2.READY, "port": 7})
    assert launch_v2.main([]) == 0
    assert capsys.readouterr().out == (
        launch_v2.READY_PREFIX + '{"contract":"copilot-driver.host-ready","port":7}\n'
    )


def test_reply_sends_once_then_closes(pipe: _Pipe) -> None:
    reply = launch_v2_host._Reply(pipe.write_fd)
    reply.error("busy")
    pipe.closed(pipe.write_fd, by_test=False)
    reply.error("fenced")
    assert os.read(pipe.read_fd, 100) == b'{"error":"busy"}\n'
    assert os.read(pipe.read_fd, 100) == b""


def test_reply_ignores_a_foreground_that_gave_up(pipe: _Pipe) -> None:
    pipe.closed(pipe.read_fd)
    launch_v2_host._Reply(pipe.write_fd).send({"port": 1})  # EPIPE: the Host carries on
    pipe.closed(pipe.write_fd, by_test=False)


def test_pinned_kill_refuses_an_identity_the_census_did_not_see() -> None:
    sent: list[tuple[int, int]] = []

    def sender(pidfd: int, signum: int) -> None:
        sent.append((pidfd, signum))

    me, fields = os.getpid(), _stat_fields(os.getpid())
    assert fields is not None
    ticks, sid = fields[19], int(fields[3])
    # A reused PID shows other start ticks or another session: never signalled.
    assert not _kill_pinned(me, str(int(ticks) + 1), sid, sender=sender)
    assert not _kill_pinned(me, ticks, sid + 1, sender=sender)
    gone = subprocess.Popen(["true"])
    gone.wait()
    assert not _kill_pinned(gone.pid, ticks, sid, sender=sender)
    assert sent == []
    # Only the exact census identity is signalled, through its pidfd.
    assert _kill_pinned(me, ticks, sid, sender=sender)
    assert len(sent) == 1 and sent[0][1] == signal.SIGKILL


def test_kill_host_refuses_a_reused_host_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    killed: list[int] = []

    def record(pid: int, *_args: object, **_kwargs: object) -> bool:
        killed.append(pid)
        return True

    monkeypatch.setattr(sys.modules[__name__], "_kill_pinned", record)
    fields = _stat_fields(os.getpid())
    assert fields is not None
    # This PID now belongs to a process that started at other ticks.
    _kill_host({"host_pid": os.getpid(), "host_start_ticks": int(fields[19]) + 1})
    _kill_host(None)
    assert killed == []


_FAILED_START_SCRIPT = r"""
import asyncio, json, os, signal, socket, sys, time
from agent_remote_driver import preference_attestation
from agent_remote_driver.session_host import host_custody, host_shutdown, launch_v2_host
from agent_remote_driver.session_host import host_registration as reg
from agent_remote_driver.session_host import preference_spawn
from agent_remote_driver.session_host.host import SessionHost
from agent_remote_driver.session_host.launch_v2 import LaunchRequest

PIDFILE, SCENARIO = sys.argv[1], sys.argv[2]
# Copilot starts a setsid grandchild that only the drain, not copilot's
# death, can end. In "hold" mode it also keeps copilot's stdout open; in
# "flood" mode copilot then writes a line longer than the reader's limit;
# in "stubborn" mode it holds stdout and ignores SIGTERM.
COPILOT = '''
import os, signal, subprocess, sys, time
pidfile, mode = sys.argv[1], sys.argv[2]
if mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
out = None if mode in ("hold", "stubborn") else subprocess.DEVNULL
p = subprocess.Popen(["sleep", "60"], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL)
with open(pidfile + ".tmp", "w") as f:
    f.write(str(p.pid))
os.replace(pidfile + ".tmp", pidfile)
if mode == "flood":
    print("x" * 4096, flush=True)
time.sleep(60)
'''
MODE = {"attestation": "hold", "sigterm": "hold", "reader": "flood",
        "expired-reap": "stubborn"}.get(SCENARIO, "quiet")
read_fd, write_fd = os.pipe()
os.set_blocking(read_fd, False)
removed, written, observed, spawned, pid_killed = [], [], {}, [], []
real_drain, real_reap = launch_v2_host.drain, host_custody.reap_child
real_kill = host_shutdown.kill_child
real_serve = SessionHost.serve


def wait_for_grandchild():
    deadline = time.monotonic() + 20
    while not os.path.exists(PIDFILE) and time.monotonic() < deadline:
        time.sleep(0.02)


async def fake_spawn(argv, cwd, env, **_policy):
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", COPILOT, PIDFILE, MODE, limit=1024,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    spawned.append(process.pid)
    return process


def recording_kill(pid, **kwargs):
    pid_killed.append(pid)
    real_kill(pid, **kwargs)


def failing_write(dirfd, **_facts):
    wait_for_grandchild()
    raise reg.RegistrationError("unsafe-directory")


def sigterm_write(dirfd, **_facts):
    # The owner stop is installed only after the ready reply; the signal is
    # handled once the publication and the reply have run.
    os.kill(os.getpid(), signal.SIGTERM)
    written.append(1)


async def stalled_serve(self, *args, **kwargs):
    # The bind stalls until the shutdown routine, started by an owner stop
    # (a SIGTERM) or by the Host itself, would have finished.
    while not os.path.exists(PIDFILE):
        await asyncio.sleep(0.02)
    if SCENARIO == "bind-sigterm":
        os.kill(os.getpid(), signal.SIGTERM)
    else:
        self.v2_shutdown.start()
    await asyncio.wait_for(self.v2_shutdown.finished.wait(), 25)
    return await real_serve(self, *args, **kwargs)


def broken_host(*_args, **_kwargs):
    wait_for_grandchild()
    raise RuntimeError("constructor failed")


def prepare_launch(argv, env, cwd):
    reader, writer = socket.socketpair()
    return ["copilot"], env, {}, reader, writer


def read_frame(reader):
    wait_for_grandchild()
    if SCENARIO == "sigterm":
        # The owner stop is not installed yet: the launch is cancelled.
        os.kill(os.getpid(), signal.SIGTERM)
        try:
            reader.recv(1)
        except OSError:
            pass
    return {}


def verify_frame(*_args):
    raise ValueError("attestation rejected")


async def quick_reap(child, grace=5.0, *, terminate_grace=0.0):
    # The spawn's own bounded reap, at test speed.
    observed.setdefault("reaps", []).append(terminate_grace)
    await real_reap(child, 0.3, terminate_grace=min(terminate_grace, 0.3))


async def expired_reap(child, grace=5.0, *, terminate_grace=0.0):
    # The spawn's bounded reap runs out while the wrapper ignores SIGTERM.
    observed.setdefault("reaps", []).append(terminate_grace)
    child.terminate()
    await asyncio.sleep(0.3)


async def late_reap(child, grace=5.0, **_kwargs):
    # The teardown's reap also runs out; its kill lands only later, by the
    # process object, while the drain is already waiting.
    def kill():
        if child.returncode is None:
            child.kill()

    asyncio.get_running_loop().call_later(0.5, kill)


async def observed_drain(*args, **kwargs):
    try:
        observed["reply"] = os.read(read_fd, 400).decode()
    except BlockingIOError:
        observed["reply"] = None
    # A SIGTERM during the failure teardown is ignored, never fatal.
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.sleep(0.05)
    observed["remaining"] = await real_drain(*args, **kwargs)
    return observed["remaining"]


async def main():
    if not host_shutdown.set_child_subreaper():
        print(json.dumps({"skip": "no child subreaper"}))
        return
    launch_v2_host._spawn_child = fake_spawn
    launch_v2_host.drain = observed_drain
    host_shutdown.kill_child = recording_kill
    reg.write_registration = lambda dirfd, **facts: written.append(1)
    reg.remove_launch_files = lambda *args: removed.append(args)
    argv = ["copilot"]
    if SCENARIO == "registration":
        reg.write_registration = failing_write
    elif SCENARIO == "write-sigterm":
        reg.write_registration = sigterm_write
    elif SCENARIO in ("bind-sigterm", "early-shutdown"):
        SessionHost.serve = stalled_serve
    elif SCENARIO == "constructor":
        launch_v2_host.SessionHost = broken_host
    elif SCENARIO in ("attestation", "sigterm", "expired-reap"):
        argv = [preference_attestation.SHELL_MARKER, "copilot"]
        preference_spawn.prepare_launch = prepare_launch
        preference_spawn.read_frame = read_frame
        preference_spawn.verify_frame = verify_frame
        host_custody.reap_child = quick_reap
        if SCENARIO == "expired-reap":
            host_custody.reap_child = expired_reap
            launch_v2_host.reap_child = late_reap
    request = LaunchRequest("sid-1", "0" * 32, {"boot_id": "boot"}, None, None, argv)
    held = launch_v2_host.Held(-1, os.getpid(), 1, os.getsid(0))
    error = None
    try:
        await launch_v2_host.run_v2_host.__wrapped__(
            -1, request, "ab" * 32, held, launch_v2_host._Reply(write_fd))
    except asyncio.CancelledError:
        error = "cancelled"
    except Exception as exc:
        # The Host re-raises its original failure after the teardown.
        error = getattr(exc, "code", type(exc).__name__)
    if "reply" not in observed:
        try:
            observed["reply"] = os.read(read_fd, 400).decode()
        except BlockingIOError:
            observed["reply"] = None
    grandchild = int(open(PIDFILE).read())
    try:
        os.kill(grandchild, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    print(json.dumps({"error": error, "alive": alive, "removed": len(removed),
                      "written": len(written),
                      "children": sorted(host_shutdown.list_children() or []),
                      "held_pid_killed": sorted(set(spawned) & set(pid_killed)), **observed}))

asyncio.run(main())
"""

_READY_FIELDS = {"host_pid", "host_sid", "host_start_ticks", "port"}


def _run_failed_start(tmp_path: Path, scenario: str) -> dict[str, Any]:
    # Never in pytest's own process: becoming a subreaper is irreversible.
    env = {
        key: value for key, value in os.environ.items() if key not in _SCRUBBED
    }
    env["PYTHONPATH"] = os.pathsep.join(path for path in sys.path if path)
    result = subprocess.run(
        [sys.executable, "-c", _FAILED_START_SCRIPT, str(tmp_path / "grandchild.pid"), scenario],
        capture_output=True, text=True, timeout=120, env=env, check=False,
    )
    assert result.returncode == 0, result.stderr
    outcome = json.loads(result.stdout.strip().splitlines()[-1])
    if "skip" in outcome:
        pytest.skip(outcome["skip"])
    return cast(dict[str, Any], outcome)


@pytest.mark.parametrize(("scenario", "error", "reply", "reaps"), [
    # Registration publication fails after copilot started.
    ("registration", "unsafe-directory", {"error": "unsafe-directory"}, None),
    # The Host object cannot be built around a running copilot.
    ("constructor", "RuntimeError", {"error": "host-failed"}, None),
    # Attestation rejected; the wrapper's descendant even holds its stdout.
    ("attestation", "ValueError", {"error": "host-failed"}, [5]),
    # SIGTERM while copilot is being attested, before the owner stop exists.
    ("sigterm", "cancelled", {"error": "host-failed"}, [5]),
    # Attestation rejected and every bounded reap of the wrapper runs out.
    ("expired-reap", "ValueError", {"error": "host-failed"}, [5]),
    # The child-output reader fails while copilot runs, after the reply.
    ("reader", "host-failed", _READY_FIELDS, None),
    # SIGTERM while the Host binds: no owner stop before the ready reply.
    ("bind-sigterm", "cancelled", {"error": "host-failed"}, None),
    # The Host's own shutdown routine starts and finishes during the bind:
    # nothing is published, and its drain-complete step removes nothing.
    ("early-shutdown", "host-failed", {"error": "host-failed"}, None),
])
def test_failed_start_drains_descendants_and_keeps_the_claim(
    tmp_path: Path, scenario: str, error: str, reply: Any, reaps: list[float] | None,
) -> None:
    outcome = _run_failed_start(tmp_path, scenario)
    sent = json.loads(outcome.pop("reply"))
    assert (set(sent) if isinstance(reply, set) else sent) == reply
    assert outcome.pop("reaps", None) == reaps
    # A registration is published only by a launch that sends a ready line.
    assert outcome.pop("written") == (1 if isinstance(reply, set) else 0)
    # Every failure after the claim ends in the one failure teardown: the
    # foreground was answered before the drain began, the orphaned setsid
    # grandchild was killed and reaped, a SIGTERM during the teardown was
    # ignored, and the spent claim's files were never removed. A spawned
    # process is only ever signalled through its process object, never by
    # a PID its child watcher may already have reaped.
    assert outcome == {
        "error": error, "remaining": 0, "alive": False, "removed": 0, "children": [],
        "held_pid_killed": [],
    }


def test_a_sigterm_during_publication_ends_in_the_complete_shutdown(tmp_path: Path) -> None:
    outcome = _run_failed_start(tmp_path, "write-sigterm")
    # The registration and the ready reply go out first; the owner stop then
    # runs the routine, whose drain-complete step removes the launch files.
    assert set(json.loads(outcome.pop("reply"))) == _READY_FIELDS
    assert outcome == {
        "error": None, "alive": False, "removed": 1, "written": 1, "children": [],
        "held_pid_killed": [],
    }


@pytest.mark.asyncio
async def test_a_sigterm_the_guard_handles_after_the_hand_off_reaches_the_owner_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # asyncio picks a signal's handler when it reads the signal and runs it
    # later, so the guard can see a SIGTERM after the Host became ready. It
    # must not cancel the ready Host, only deliver the signal, once, to the
    # owner stop that now holds it.
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
    guard = launch_v2_host._TermGuard()
    guard.hand_off()
    guard._on_sigterm()
    guard._on_sigterm()
    await asyncio.sleep(0)
    assert sent == [(os.getpid(), signal.SIGTERM)]


class _HeldProcess:
    """A spawned process whose wait has not settled (its reap timed out)."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.settle = asyncio.Event()

    async def wait(self) -> int:
        await self.settle.wait()
        return -9


@pytest.mark.asyncio
async def test_a_spawn_is_held_before_anything_after_it_can_raise() -> None:
    started = launch_v2_host._Started()
    process = _HeldProcess(4242)

    async def spawn(*_args: Any) -> _HeldProcess:
        return process

    async def lost(*_args: Any) -> None:
        raise OSError("stderr log failed after the process started")

    assert await started.holding(spawn)("argv") is process
    assert started.held == [process] and not started.unheld
    with pytest.raises(OSError):
        await started.holding(lost)("argv")
    assert started.held == [process] and started.unheld


@pytest.mark.asyncio
@pytest.mark.parametrize("unheld", [False, True])
async def test_the_failure_teardown_keeps_custody_of_a_process_whose_reap_timed_out(
    monkeypatch: pytest.MonkeyPatch, unheld: bool,
) -> None:
    process = _HeldProcess(4242)
    started = launch_v2_host._Started()
    started.held.append(process)
    started.unheld = unheld
    seen: dict[str, Any] = {}

    async def timed_out_reap(_process: Any) -> None:
        return None

    async def drain(held: Any, _deadline: float, **kwargs: Any) -> int:
        seen["held"] = [(pid, wait.done()) for wait, pid in held]
        seen["require_pin"] = kwargs["require_pin"]
        process.settle.set()
        await held[0][0]
        return 0

    async def no_stderr(_process: Any) -> None:
        return None

    monkeypatch.setattr(launch_v2_host, "reap_child", timed_out_reap)
    monkeypatch.setattr(launch_v2_host, "drain", drain)
    monkeypatch.setattr(launch_v2_host, "finish_stderr_capture", no_stderr)
    read_fd, write_fd = os.pipe()
    try:
        remaining = await launch_v2_host.fail_teardown(
            launch_v2_host._Reply(write_fd), "host-failed", started,
        )
        assert json.loads(os.read(read_fd, 4096)) == {"error": "host-failed"}
    finally:
        os.close(read_fd)
    # The drain gets the process's own wait, still pending, so it excludes
    # the PID rather than treating it as an orphan; a lost process object
    # restricts the drain to pinned kills.
    assert remaining == 0
    assert seen == {"held": [(4242, False)], "require_pin": unheld}


def test_entry_routes_before_the_launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, list[str]]] = []

    def recorder(name: str, code: int) -> Callable[[list[str]], int]:
        def run(argv: list[str]) -> int:
            calls.append((name, list(argv)))
            return code
        return run

    monkeypatch.setattr(reg, "main", recorder("registration", 5))
    monkeypatch.setattr(launch_v2, "main", recorder("launch", 6))
    monkeypatch.setattr(launcher, "main", recorder("launcher", 7))
    assert entry.main(["--prepare-launch", "--session", _SID]) == 5
    assert entry.main(["--launch-v2", "--session", _SID]) == 6
    assert entry.main(["--support-json"]) == 7
    assert entry.main(["--port", "0", "--", "--launch-v2"]) == 7
    assert calls == [
        ("registration", ["--prepare-launch", "--session", _SID]),
        ("launch", ["--session", _SID]),
        ("launcher", ["--support-json"]),
        ("launcher", ["--port", "0", "--", "--launch-v2"]),
    ]
    assert entry._REGISTRATION_COMMANDS == reg.COMMANDS == launcher._REGISTRATION_COMMANDS


def test_support_advertises_v2_only_through_the_front_door() -> None:
    def declare(*, legacy: bool) -> dict[str, Any]:
        policies = ("legacy",) if legacy else ("acp",)
        return support.support_info(
            legacy=legacy, headed_available=False, lifetime_policies=policies,
        )

    direct = declare(legacy=False)
    with support.v2_front_door():
        current, legacy = declare(legacy=False), declare(legacy=True)
    after = declare(legacy=False)
    assert current["host_auth"] == [1, 2] and current["registration"] == 2
    for declaration in (direct, legacy, after):
        assert "host_auth" not in declaration and "registration" not in declaration


def test_only_the_entry_front_door_declares_v2(capsys: pytest.CaptureFixture[str]) -> None:
    # launcher.main alone cannot route --launch-v2, so its callers (the
    # installed application and the headed bundle check) declare v1.
    assert launcher.main(["--support-json"]) == 0
    direct = json.loads(capsys.readouterr().out)
    assert entry.main(["--support-json"]) == 0
    routed = json.loads(capsys.readouterr().out)
    assert "host_auth" not in direct and "registration" not in direct
    assert routed["host_auth"] == [1, 2] and routed["registration"] == 2


def test_foreground_imports_stay_light(bundle: Path) -> None:
    program = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "import agent_remote_driver.session_host as package\n"
        "import agent_remote_driver.session_host.entry, agent_remote_driver.session_host.launch_v2\n"
        "light = 'asyncio' not in sys.modules and 'agent_remote_driver.session_host.launcher' not in sys.modules\n"
        "print(light, package.MsgType.PONG.name)\n"
        "try:\n    package.missing\nexcept AttributeError:\n    print('missing')\n"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-S", "-c", program, str(bundle)],
        capture_output=True, text=True, timeout=30,
    )
    assert done.stdout.split() == ["True", "PONG", "missing"], done.stderr
