"""Nonblocking command-pipe backpressure retains the original finite deadline."""

import errno
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_procutil import command_pipe


@pytest.mark.parametrize("platform", ["nt", "posix"])
def test_crt_full_pipe_is_retryable_only_on_windows(
    monkeypatch: pytest.MonkeyPatch, platform: str,
) -> None:
    writes: list[bytes] = []
    sleeps: list[float] = []

    def write(fd: int, data: memoryview) -> int:
        writes.append(bytes(data))
        if len(writes) == 1:
            raise OSError(errno.ENOSPC, "fixture full pipe")
        return len(data)

    monkeypatch.setattr(command_pipe, "os", SimpleNamespace(name=platform, write=write))
    monkeypatch.setattr("agent_procutil.command_pipe.time.sleep", sleeps.append)
    pipe = command_pipe.CommandPipe()
    pipe._stdin = SimpleNamespace(fileno=lambda: 42)
    if platform == "nt":
        pipe.write(b"frame\n")
        assert writes == [b"frame\n", b"frame\n"] and len(sleeps) == 1
    else:
        with pytest.raises(OSError) as caught:
            pipe.write(b"frame\n")
        assert caught.value.errno == errno.ENOSPC
        assert len(writes) == 1 and not sleeps


def test_crt_full_pipe_still_obeys_original_write_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    writes: list[bytes] = []

    def write(fd: int, data: memoryview) -> int:
        writes.append(bytes(data))
        raise OSError(errno.ENOSPC, "fixture full pipe")

    monkeypatch.setattr(command_pipe, "os", SimpleNamespace(name="nt", write=write))
    monkeypatch.setattr(command_pipe, "time", SimpleNamespace(
        monotonic=lambda: now[0],
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    ))
    pipe = command_pipe.CommandPipe()
    pipe._stdin = SimpleNamespace(fileno=lambda: 42)
    with pytest.raises(TimeoutError):
        pipe.write(b"frame\n")
    assert 1 <= now[0] < 1.006 and writes


@pytest.mark.skipif(sys.platform != "linux", reason="Linux command guardian")
def test_native_guardian_starts_with_an_events_fd_above_select_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.platform != "linux":
        return
    import fcntl
    import resource

    soft_limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    if 0 < soft_limit <= 1024:
        pytest.skip("test requires a descriptor above 1023")
    open_pipe = os.pipe
    calls = 0

    def move_events_reader() -> tuple[int, int]:
        nonlocal calls
        read, write = open_pipe()
        calls += 1
        if calls != 2:
            return read, write
        try:
            moved = int(fcntl.fcntl(read, fcntl.F_DUPFD_CLOEXEC, 1024))
        except BaseException:
            os.close(write)
            raise
        finally:
            os.close(read)
        return moved, write

    result = tmp_path / "command-received"
    code = (
        "import sys; from pathlib import Path; "
        "Path(sys.argv[1]).write_bytes(sys.stdin.buffer.readline())"
    )
    pipe = command_pipe.CommandPipe()
    try:
        with monkeypatch.context() as events:
            events.setattr(os, "pipe", move_events_reader)
            pipe.start([sys.executable, "-c", code, str(result)], str(tmp_path), dict(os.environ))
        assert pipe._events is not None and pipe._events >= 1024
        pipe.write(b"guardian ready\n")
        deadline = time.monotonic() + 2
        while not pipe.exited() and time.monotonic() < deadline:
            time.sleep(.01)
        assert result.read_bytes() == b"guardian ready\n"
    finally:
        pipe.close(time.monotonic() + 4)
