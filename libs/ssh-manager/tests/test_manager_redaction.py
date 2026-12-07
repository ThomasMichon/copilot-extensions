"""``ConnectionManager`` honors ``redact_diagnostics`` end to end.

The real manager runs every connect, exec and disconnect; only the transport
effects are faked: the ``ssh`` process launch (``spawn_in_kill_on_close_job``),
the ControlMaster socket and process-tree termination. Every recorded value --
host key, alias, hostname, user, config file, identity file, command, socket
path and ssh output -- is secret-bearing, and no log record (any level, any
logger, formatted tracebacks included), raised error or dial-log entry may
carry one. The default policy keeps the full diagnostics.
"""

from __future__ import annotations

import asyncio
import logging
import traceback
from pathlib import Path
from typing import Any, cast

import pytest

import ssh_manager.manager as manager_mod
import ssh_manager.proxy as proxy_mod
from ssh_manager import exec_with_retry
from ssh_manager.config_sources import SSHConfig
from ssh_manager.manager import ConnectionManager
from ssh_manager.platform import MultiplexMode, PlatformInfo

_REAL_TERMINATE = manager_mod._terminate_process_tree
SECRET = "sk-SECRETtoken0123456789"
HOST = "secret-mesh-host.example"
KEY = f"mesh:{HOST}:{SECRET}"
COMMAND = f"echo {SECRET}"
VALUES = (SECRET, HOST)


class _Source:
    def __init__(self, config: SSHConfig) -> None:
        self._config = config

    def get_ssh_config(self) -> SSHConfig:
        return self._config

    def refresh(self) -> SSHConfig:
        return self._config


class _Proc:
    """A finished ``ssh`` process whose output names the secret."""

    def __init__(self, returncode: int | None, stderr: bytes = b"") -> None:
        self.pid = 4242
        self.returncode = returncode
        self._stderr = stderr
        self.stderr: asyncio.StreamReader | None = None
        if stderr:
            reader = asyncio.StreamReader()
            reader.feed_data(stderr)
            reader.feed_eof()
            self.stderr = reader

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:  # noqa: A002
        return f"out {SECRET}".encode(), self._stderr

    async def wait(self) -> int:
        return self.returncode or 0


class _Ssh:
    """Fake ``ssh`` launches: records argv, creates the ControlMaster socket."""

    def __init__(self, *, master: bool = True, exec_rc: int = 0) -> None:
        self.master = master
        self.exec_rc = exec_rc
        self.argv: list[tuple[str, ...]] = []
        self.fail: dict[str, BaseException] = {}

    async def spawn(self, *args: str, **_kwargs: Any) -> tuple[_Proc, None]:
        self.argv.append(args)
        role = "exit" if "-O" in args else "master" if "ControlMaster=yes" in args else "exec"
        if role in self.fail:
            raise self.fail[role]
        if role == "master":
            if self.master:
                socket = next(a.split("=", 1)[1] for a in args if a.startswith("ControlPath="))
                Path(socket).touch()
            return _Proc(None, f"ssh: connect to {HOST} as {SECRET} refused".encode()), None
        if role == "exit":
            return _Proc(0), None
        stderr = f"bash: {SECRET}: denied".encode()
        return _Proc(self.exec_rc, stderr if self.exec_rc else b""), None

    def count(self, role: str) -> int:
        def matches(args: tuple[str, ...]) -> bool:
            if role == "master":
                return "ControlMaster=yes" in args
            return "-O" not in args and "ControlMaster=yes" not in args
        return sum(1 for args in self.argv if matches(args))


def _config() -> SSHConfig:
    return SSHConfig(
        host_alias=HOST, hostname=HOST, user=f"user-{SECRET}", port=2222,
        config_file=f"/cfg/{SECRET}/config", identity_file=f"/keys/{SECRET}",
    )


def _platform(tmp_path: Path, mode: MultiplexMode = MultiplexMode.CONTROL_MASTER) -> PlatformInfo:
    return PlatformInfo(mode=mode, socket_dir=tmp_path / "sockets", max_socket_path=108)


@pytest.fixture
def ssh(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> _Ssh:
    fake = _Ssh()
    real_sleep = asyncio.sleep

    async def no_terminate(_proc: Any, **_kwargs: Any) -> None:
        return None

    async def fast_sleep(_delay: float, *args: Any, **kwargs: Any) -> Any:
        return await real_sleep(0, *args, **kwargs)

    monkeypatch.setattr(proxy_mod, "spawn_in_kill_on_close_job", fake.spawn)
    monkeypatch.setattr(proxy_mod, "_is_windows", lambda: False)
    monkeypatch.setattr(manager_mod, "_terminate_process_tree", no_terminate)
    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    caplog.set_level(logging.DEBUG)
    for name in ("ssh-manager", "agent-procutil", "asyncio"):
        caplog.set_level(logging.DEBUG, logger=name)
    return fake


def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(_self: ConnectionManager, socket: Path) -> None:
        raise TimeoutError(f"Socket {socket} did not appear")

    monkeypatch.setattr(ConnectionManager, "_wait_for_socket", never)


def _rendered(caplog: pytest.LogCaptureFixture, *errors: BaseException) -> str:
    parts: list[str] = []
    for record in caplog.records:
        parts.append(record.getMessage())
        if record.exc_info and record.exc_info[1] is not None:
            parts.append("".join(traceback.format_exception(record.exc_info[1])))
    parts.extend("".join(traceback.format_exception(error)) for error in errors)
    return "\n".join(parts)


def _assert_value_free(text: str) -> None:
    for value in VALUES:
        assert value not in text


def _dial_entries() -> list[Path]:
    from ssh_manager import dial_log

    return [path for path in dial_log.log_dir().glob("*") if path.is_file()]


@pytest.mark.asyncio
async def test_policy_keeps_connect_exec_and_disconnect_value_free(
    tmp_path: Path, ssh: _Ssh, caplog: pytest.LogCaptureFixture,
) -> None:
    ssh.exec_rc = 7
    ssh.fail["exit"] = FileNotFoundError(f"no ssh at /opt/{SECRET}")
    manager = ConnectionManager(_platform(tmp_path), redact_diagnostics=True)

    await manager.ensure_connected(KEY, _Source(_config()), [])
    result = await manager.exec_command(KEY, COMMAND, timeout=5.0)
    await manager.disconnect(KEY)

    # The result is returned as-is; only diagnostics are withheld.
    assert result.exit_code == 7
    assert SECRET in result.stderr
    rendered = _rendered(caplog)
    assert "Connected to <redacted>" in rendered
    assert "Graceful disconnect failed for <redacted>" in rendered
    _assert_value_free(rendered)
    assert ssh.count("master") == 1


@pytest.mark.asyncio
async def test_call_policy_stays_on_for_the_host_key(
    tmp_path: Path, ssh: _Ssh, caplog: pytest.LogCaptureFixture,
) -> None:
    manager = ConnectionManager(_platform(tmp_path))

    await manager.ensure_connected(KEY, _Source(_config()), [], redact_diagnostics=True)
    # Later calls that do not ask (a shared manager's disconnect_all, a
    # reconnect) still keep this key value-free.
    await manager.exec_command(KEY, COMMAND, timeout=5.0)
    await manager.disconnect_all()

    assert manager.redacts(KEY)
    assert not manager.redacts("other")
    rendered = _rendered(caplog)
    assert "exec_command on <redacted>: <redacted>" in rendered
    assert "Disconnected" in rendered
    _assert_value_free(rendered)


@pytest.mark.asyncio
async def test_a_reconnect_keeps_the_policy(
    tmp_path: Path, ssh: _Ssh, caplog: pytest.LogCaptureFixture,
) -> None:
    manager = ConnectionManager(_platform(tmp_path))
    source = _Source(_config())

    info = await manager.ensure_connected(KEY, source, [], redact_diagnostics=True)
    master: Any = info.master_process
    master.returncode = 255
    await manager.ensure_connected(KEY, source, [])

    rendered = _rendered(caplog)
    assert "Master process died for <redacted>" in rendered
    _assert_value_free(rendered)
    assert ssh.count("master") == 2


@pytest.mark.asyncio
async def test_a_controlmaster_timeout_is_retried_and_value_free(
    tmp_path: Path, ssh: _Ssh, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_socket(monkeypatch)
    manager = ConnectionManager(_platform(tmp_path))

    with pytest.raises(ConnectionError) as caught:
        await manager.ensure_connected(KEY, _Source(_config()), [], redact_diagnostics=True)

    error = caught.value
    assert ssh.count("master") == 3
    assert error.__cause__ is None
    assert error.__context__ is None
    rendered = _rendered(caplog, error)
    assert "retrying" in rendered
    _assert_value_free(rendered)
    assert _dial_entries() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "attempts"),
    [(FileNotFoundError(f"/opt/{SECRET}/ssh"), 1), (ConnectionResetError(f"reset {HOST}"), 3)],
)
async def test_a_launch_failure_retries_as_its_unredacted_type_would(
    tmp_path: Path, ssh: _Ssh, caplog: pytest.LogCaptureFixture,
    failure: BaseException, attempts: int,
) -> None:
    ssh.fail["master"] = failure
    manager = ConnectionManager(_platform(tmp_path), redact_diagnostics=True)

    with pytest.raises(OSError) as caught:
        await manager.ensure_connected(KEY, _Source(_config()), [])

    assert ssh.count("master") == attempts
    assert type(failure).__name__ in str(caught.value)
    _assert_value_free(_rendered(caplog, caught.value))


@pytest.mark.asyncio
async def test_exec_failures_are_value_free(
    tmp_path: Path, ssh: _Ssh, caplog: pytest.LogCaptureFixture,
) -> None:
    manager = ConnectionManager(_platform(tmp_path), redact_diagnostics=True)

    with pytest.raises(RuntimeError) as missing:
        await manager.exec_command(KEY, COMMAND)
    await manager.ensure_connected(KEY, _Source(_config()), [])
    ssh.fail["exec"] = OSError(f"spawn failed for {HOST}: {SECRET}")
    with pytest.raises(OSError) as failed:
        await manager.exec_command(KEY, COMMAND)

    assert type(missing.value) is RuntimeError
    _assert_value_free(_rendered(caplog, missing.value, failed.value))


@pytest.mark.asyncio
async def test_direct_mode_execs_leave_no_dial_log_under_the_policy(
    tmp_path: Path, ssh: _Ssh, caplog: pytest.LogCaptureFixture,
) -> None:
    manager = ConnectionManager(_platform(tmp_path, MultiplexMode.DIRECT))

    await manager.ensure_connected(KEY, _Source(_config()), [], redact_diagnostics=True)
    await manager.exec_command(KEY, COMMAND)
    ssh.fail["exec"] = OSError(f"spawn failed for {HOST}")
    with pytest.raises(OSError) as failed:
        await manager.exec_command(KEY, COMMAND)

    assert _dial_entries() == []
    _assert_value_free(_rendered(caplog, failed.value))


@pytest.mark.asyncio
async def test_retry_warnings_follow_the_policy(
    tmp_path: Path, ssh: _Ssh, caplog: pytest.LogCaptureFixture,
) -> None:
    ssh.exec_rc = 255
    manager = ConnectionManager(_platform(tmp_path))
    await manager.ensure_connected(KEY, _Source(_config()), [], redact_diagnostics=True)

    async def reconnect() -> None:
        raise ConnectionError(f"reconnect to {HOST} failed")

    result = await exec_with_retry(manager, KEY, COMMAND, attempts=2, reconnect=reconnect)

    assert result.exit_code == 255
    rendered = _rendered(caplog)
    assert "Transient SSH failure on <redacted>" in rendered
    assert "Reconnect before retry on <redacted> failed" in rendered
    _assert_value_free(rendered)


@pytest.mark.asyncio
async def test_retry_diagnostics_follow_an_opt_in_during_the_retry(
    tmp_path: Path, ssh: _Ssh, caplog: pytest.LogCaptureFixture,
) -> None:
    """4828767864: the policy is read as each retry diagnostic is written."""
    ssh.exec_rc = 255
    manager = ConnectionManager(_platform(tmp_path))
    source = _Source(_config())
    await manager.ensure_connected(KEY, source, [])
    caplog.clear()
    calls = 0

    async def reconnect() -> None:
        nonlocal calls
        calls += 1
        # Another caller opts the key in after the first failure.
        await manager.ensure_connected(KEY, source, [], redact_diagnostics=True)
        raise ConnectionError(f"reconnect to {HOST} failed: {SECRET}")

    result = await exec_with_retry(manager, KEY, COMMAND, attempts=3, reconnect=reconnect)

    assert result.exit_code == 255
    assert calls == 2
    warnings = [
        i for i, r in enumerate(caplog.records) if "Transient SSH failure" in r.getMessage()
    ]
    assert len(warnings) == 2
    # The first warning predates the opt-in; everything after it is value-free.
    assert HOST in caplog.records[warnings[0]].getMessage()
    later = caplog.records[warnings[0] + 1:]
    rendered = "\n".join(r.getMessage() for r in later)
    assert "Transient SSH failure on <redacted> (attempt 2/3" in rendered
    assert rendered.count("Reconnect before retry on <redacted> failed: <redacted>") == 2
    _assert_value_free(rendered)


@pytest.mark.asyncio
async def test_an_opt_in_during_a_connect_redacts_its_later_diagnostics_and_exit(
    tmp_path: Path, ssh: _Ssh, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call already running follows the policy once another caller turns it on."""
    manager = ConnectionManager(_platform(tmp_path))
    marks: list[int] = []

    async def opted_in_then_missing(_self: ConnectionManager, socket: Path) -> None:
        if not marks:
            marks.append(len(caplog.records))
            # Opts the key in (and fails: there is no connection yet).
            with pytest.raises(RuntimeError):
                await manager.exec_command(KEY, COMMAND, redact_diagnostics=True)
        raise TimeoutError(f"Socket {socket} did not appear")

    monkeypatch.setattr(ConnectionManager, "_wait_for_socket", opted_in_then_missing)

    with pytest.raises(ConnectionError) as caught:
        await manager.ensure_connected(KEY, _Source(_config()), [])

    error = caught.value
    assert type(error).__name__ == "RedactedSSHConnectionError"
    assert error.__cause__ is None
    assert error.__context__ is None
    assert ssh.count("master") == 3
    later = caplog.records[marks[0]:]
    rendered = "\n".join(r.getMessage() for r in later)
    assert "retrying" in rendered
    _assert_value_free(rendered + "\n" + "".join(traceback.format_exception(error)))
    assert _dial_entries() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["master", "exec"])
@pytest.mark.parametrize("failure_type", [TimeoutError, RuntimeError])
async def test_a_launch_timeout_or_runtime_error_keeps_its_type(
    tmp_path: Path, ssh: _Ssh, caplog: pytest.LogCaptureFixture,
    stage: str, failure_type: type[Exception],
) -> None:
    """4828767970: PASSTHROUGH holds for a failure the launch already withheld."""
    manager = ConnectionManager(_platform(tmp_path), redact_diagnostics=True)
    if stage == "exec":
        await manager.ensure_connected(KEY, _Source(_config()), [])
    ssh.fail[stage] = failure_type(f"launch of ssh to {HOST} failed: {SECRET}")

    with pytest.raises(failure_type) as caught:
        if stage == "master":
            await manager.ensure_connected(KEY, _Source(_config()), [])
        else:
            await manager.exec_command(KEY, COMMAND)

    error = caught.value
    assert type(error) is failure_type
    assert error.args == ()
    assert error.__cause__ is None
    assert error.__context__ is None
    # Not retried as a ConnectionError would be, as without the policy.
    assert ssh.count("master") == 1
    _assert_value_free(_rendered(caplog, error))


@pytest.mark.asyncio
async def test_the_default_policy_keeps_full_diagnostics(
    tmp_path: Path, ssh: _Ssh, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = ConnectionManager(_platform(tmp_path))
    await manager.ensure_connected(KEY, _Source(_config()), [])
    await manager.exec_command(KEY, COMMAND)
    await manager.disconnect(KEY)
    _no_socket(monkeypatch)

    with pytest.raises(ConnectionError) as caught:
        await manager.ensure_connected(KEY, _Source(_config()), [])

    assert type(caught.value) is ConnectionError
    assert SECRET in str(caught.value)
    rendered = _rendered(caplog)
    assert f"Connected to {KEY}" in rendered
    assert COMMAND in rendered
    assert not manager.redacts(KEY)
    assert _dial_entries() != []


def _reported(reports: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for context in reports:
        parts.append(str(context.get("message")))
        parts.append(repr(context.get("future") or context.get("task")))
        error = context.get("exception")
        if error is not None:
            parts.append("".join(traceback.format_exception(error)))
    return "\n".join(parts)


class _BrokenPipe(_Proc):
    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:  # noqa: A002
        raise OSError(f"pipe to {HOST} closed: {SECRET}")


@pytest.mark.parametrize("redact", [True, False], ids=["redacted", "default"])
def test_runner_shutdown_reports_an_exec_cleanup_failure_value_free(
    tmp_path: Path, ssh: _Ssh, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch, redact: bool,
) -> None:
    """4832114906: an exec fails, and the process-tree termination it starts is
    still pending when ``asyncio.run()`` shuts down, then fails once cancelled.

    The runner reports that cleanup task's stored failure on its own, outside
    the exec's redacted exit, so the stored object must be value-free and never
    have the exec's error chained onto it.
    """
    reports: list[dict[str, Any]] = []
    errors: list[BaseException] = []
    terminating: list[asyncio.Event] = []

    async def spawn(*args: str, **kwargs: Any) -> tuple[_Proc, None]:
        if "-O" in args or "ControlMaster=yes" in args:
            return await ssh.spawn(*args, **kwargs)
        return _BrokenPipe(None), None

    async def terminate(_proc: Any, **_kwargs: Any) -> None:
        terminating[0].set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError(f"process tree on {HOST} survived: {SECRET}") from None

    monkeypatch.setattr(proxy_mod, "spawn_in_kill_on_close_job", spawn)
    monkeypatch.setattr(manager_mod, "_terminate_process_tree", _REAL_TERMINATE)
    monkeypatch.setattr(manager_mod, "terminate_ssh_process_tree", terminate)
    manager = ConnectionManager(_platform(tmp_path), redact_diagnostics=redact)

    async def run_exec() -> None:
        try:
            await manager.exec_command(KEY, COMMAND, timeout=5.0)
        except BaseException as exc:
            errors.append(exc)
            raise

    pending: list[asyncio.Task[None]] = []

    async def main() -> None:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, context: reports.append(context))
        terminating.append(asyncio.Event())
        await manager.ensure_connected(KEY, _Source(_config()), [])
        pending.append(loop.create_task(run_exec()))
        await terminating[0].wait()

    asyncio.run(main())

    assert reports, "the runner reports the cleanup that fails during shutdown"
    text = _reported(reports) + "\n" + _rendered(caplog, *errors)
    if redact:
        _assert_value_free(text)
        assert "RuntimeError" in text
    else:
        assert SECRET in text


@pytest.mark.asyncio
async def test_a_failed_termination_stores_and_raises_only_value_free_copies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The termination task's stored failure keeps its type but no value or
    chain, and the caller raises a separate copy, never that stored object."""
    cleanups: list[asyncio.Task[Any]] = []

    async def terminate(_proc: Any, **_kwargs: Any) -> None:
        cleanups.append(cast("asyncio.Task[Any]", asyncio.current_task()))
        raise RuntimeError(f"process tree on {HOST} survived: {SECRET}")

    monkeypatch.setattr(manager_mod, "terminate_ssh_process_tree", terminate)

    with pytest.raises(RuntimeError) as caught:
        try:
            raise OSError(f"exec on {HOST} failed: {SECRET}")
        except OSError:
            await _REAL_TERMINATE(_Proc(None), redact=True)  # type: ignore[arg-type]

    stored = cleanups[0].exception()
    assert isinstance(stored, RuntimeError)
    assert stored is not caught.value
    for error in (stored, caught.value):
        assert type(error) is RuntimeError
        assert error.args == ()
        assert error.__cause__ is None and error.__context__ is None
        _assert_value_free("".join(traceback.format_exception(error)))
