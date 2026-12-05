"""Host-only child launch options: inherited-environment unsets and stderr capture."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_remote_driver.session_host import child_io, launcher
from agent_remote_driver.session_host.child_io import (
    CHILD_ENV_UNSET_ENV,
    CHILD_STDERR_LOG_ENV,
    capture_stderr,
    stderr_tail,
    take_child_options,
)

_POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes and FIFOs")

_CHILD = """
import json, os, sys
sys.stderr.write("".join(f"noise {i:05d}\\n" for i in range(9000)))
sys.stderr.write("last diagnostic line\\n")
sys.stderr.flush()
names = ("VIRTUAL_ENV", "PYTHONHOME", "KEEP_ME", %r, %r)
print(json.dumps({name: os.environ.get(name) for name in names}), flush=True)
""" % (CHILD_ENV_UNSET_ENV, CHILD_STDERR_LOG_ENV)


def test_take_child_options_unsets_named_variables_and_consumes_the_options() -> None:
    env = {
        "VIRTUAL_ENV": "/venv", "PYTHONHOME": "/home", "KEEP_ME": "1",
        CHILD_ENV_UNSET_ENV: json.dumps(["VIRTUAL_ENV", "PYTHONHOME", "ABSENT"]),
        CHILD_STDERR_LOG_ENV: "/logs/child.log",
    }
    assert take_child_options(env) == "/logs/child.log"
    assert env == {"KEEP_ME": "1"}


@pytest.mark.parametrize(
    "raw", ["", " ", "not json", '{"VIRTUAL_ENV": 1}', '["ok", 2]', '["ok", ""]'],
)
def test_take_child_options_refuses_a_malformed_unset_list(raw: str) -> None:
    with pytest.raises(ValueError, match="JSON list of names"):
        take_child_options({CHILD_ENV_UNSET_ENV: raw, "VIRTUAL_ENV": "/venv"})


def test_take_child_options_refuses_an_empty_stderr_log_and_ignores_absent_options() -> None:
    with pytest.raises(ValueError, match="stderr log"):
        take_child_options({CHILD_STDERR_LOG_ENV: ""})
    env = {"VIRTUAL_ENV": "/venv"}
    assert take_child_options(env) is None
    assert take_child_options({CHILD_ENV_UNSET_ENV: "[]", "KEEP": "1"}) is None
    assert env == {"VIRTUAL_ENV": "/venv"}


@pytest.mark.asyncio
async def test_spawned_child_drops_unset_variables_and_keeps_a_bounded_private_stderr_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(launcher, "_require_receiving_policy", lambda *_args: None)
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "bridge-venv"))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "bridge-home"))
    log_path = tmp_path / "child-stderr.log"
    proc = await launcher._spawn_child(
        [sys.executable, "-c", _CHILD], str(tmp_path), {
            "KEEP_ME": "kept",
            CHILD_ENV_UNSET_ENV: json.dumps(["VIRTUAL_ENV", "PYTHONHOME"]),
            CHILD_STDERR_LOG_ENV: str(log_path),
        },
    )
    assert proc.stdout is not None and proc.stdin is not None
    seen = json.loads(await asyncio.wait_for(proc.stdout.readline(), 15))
    proc.stdin.close()
    assert await asyncio.wait_for(proc.wait(), 15) == 0
    for _ in range(100):
        if stderr_tail(str(log_path), 1) == "last diagnostic line":
            break
        await asyncio.sleep(0.05)

    assert seen == {
        "VIRTUAL_ENV": None, "PYTHONHOME": None, "KEEP_ME": "kept",
        CHILD_ENV_UNSET_ENV: None, CHILD_STDERR_LOG_ENV: None,
    }
    data = log_path.read_bytes()
    assert 0 < len(data) <= 64 * 1024
    assert not data.startswith(b"noise 00000")
    assert stderr_tail(str(log_path), 2).splitlines() == ["noise 08999", "last diagnostic line"]
    if os.name == "posix":
        assert stat.S_IMODE(log_path.stat().st_mode) == 0o600


def test_stderr_tail_is_empty_without_a_log(tmp_path: Path) -> None:
    assert stderr_tail(None) == ""
    assert stderr_tail(str(tmp_path / "missing.log")) == ""


def _stderr_process(*chunks: bytes) -> tuple[Any, asyncio.StreamReader]:
    reader = asyncio.StreamReader()
    for chunk in chunks:
        reader.feed_data(chunk)
    return SimpleNamespace(stderr=reader), reader


async def _drains_finished() -> None:
    loop = asyncio.get_running_loop()
    await asyncio.wait_for(
        asyncio.gather(*(task for task in child_io._DRAINS if task.get_loop() is loop)), 5,
    )


async def _drained(log_path: Path, expected: bytes) -> None:
    await _drains_finished()
    for _ in range(200):
        if log_path.exists() and log_path.read_bytes() == expected:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"stderr log never held {expected!r}")


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_reused_permissive_stderr_log_is_tightened_and_truncated(tmp_path: Path) -> None:
    log_path = tmp_path / "child-stderr.log"
    log_path.write_bytes(b"a stale and much longer diagnostic from an earlier child\n")
    log_path.chmod(0o644)
    process, reader = _stderr_process(b"fresh\n")
    reader.feed_eof()
    capture_stderr(process, str(log_path))
    await _drained(log_path, b"fresh\n")
    assert stat.S_IMODE(log_path.stat().st_mode) == 0o600


def _open_in_daemon_thread(path: str) -> BaseException | int | None:
    outcome: list[BaseException | int] = []

    def attempt() -> None:
        try:
            outcome.append(child_io._open_log(path))
        except BaseException as error:  # noqa: BLE001 -- reported to the test
            outcome.append(error)

    worker = threading.Thread(target=attempt, daemon=True)
    worker.start()
    worker.join(5)
    return outcome[0] if outcome else None


def test_stderr_log_refuses_a_fifo_without_blocking(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX FIFOs")
    fifo = tmp_path / "child-stderr.fifo"
    os.mkfifo(fifo)
    # No reader: a blocking open would wait forever for one.
    assert isinstance(_open_in_daemon_thread(str(fifo)), OSError)
    reader_fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        refused = _open_in_daemon_thread(str(fifo))
        assert isinstance(refused, OSError) and "regular file" in str(refused)
    finally:
        os.close(reader_fd)
    assert stderr_tail(str(fifo)) == ""


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_stderr_log_refuses_a_symlink(tmp_path: Path) -> None:
    target = tmp_path / "victim.txt"
    target.write_bytes(b"keep me\n")
    target.chmod(0o644)
    link = tmp_path / "child-stderr.log"
    link.symlink_to(target)
    assert isinstance(_open_in_daemon_thread(str(link)), OSError)
    process, reader = _stderr_process(b"diagnostic\n")
    reader.feed_eof()
    capture_stderr(process, str(link))
    await _drains_finished()
    await asyncio.sleep(0.1)
    assert target.read_bytes() == b"keep me\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


@pytest.mark.asyncio
async def test_slow_stderr_log_never_stalls_the_drain_and_keeps_the_newest_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    writes: list[bytes] = []
    real_rewrite = child_io._rewrite

    def slow_rewrite(fd: int, data: bytes) -> None:
        writes.append(data)
        release.wait(10)
        real_rewrite(fd, data)

    monkeypatch.setattr(child_io, "_rewrite", slow_rewrite)
    log_path = tmp_path / "child-stderr.log"
    process, reader = _stderr_process()
    capture_stderr(process, str(log_path), limit=64)
    for index in range(200):
        reader.feed_data(f"line {index:03d}\n".encode())
        await asyncio.sleep(0)
    reader.feed_eof()
    # The drain consumes everything while the first write is still blocked.
    await _drains_finished()
    assert len(writes) <= 1
    release.set()
    expected = "".join(f"line {index:03d}\n" for index in range(200)).encode()[-64:]
    await _drained(log_path, expected)
    assert len(writes) <= 2
