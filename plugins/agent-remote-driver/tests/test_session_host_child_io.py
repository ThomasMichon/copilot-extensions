"""Host-only child launch options: inherited-environment unsets and stderr capture."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import pytest

from agent_remote_driver.session_host import child_io, launcher
from agent_remote_driver.session_host.child_io import (
    CHILD_ENV_UNSET_ENV,
    CHILD_STDERR_LOG_ENV,
    capture_stderr,
    finish_stderr_capture,
    stderr_tail,
    take_child_options,
)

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
    with pytest.raises(ValueError) as refused:
        take_child_options({CHILD_ENV_UNSET_ENV: raw, "VIRTUAL_ENV": "/venv"})
    message = str(refused.value)
    assert message == f"{CHILD_ENV_UNSET_ENV} must be a JSON list of variable names"
    assert raw.strip() == "" or raw not in message


def test_take_child_options_refuses_an_empty_stderr_log_and_ignores_absent_options() -> None:
    with pytest.raises(ValueError) as refused:
        take_child_options({CHILD_STDERR_LOG_ENV: ""})
    assert str(refused.value) == f"{CHILD_STDERR_LOG_ENV} must name a file"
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
    assert await finish_stderr_capture(proc)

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


@pytest.mark.asyncio
async def test_spawn_child_strips_daemon_instance_vars_from_inherited_and_explicit_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil.daemon_instances import INSTANCE_ENV, REGISTRY_ENV

    captured_env: dict[str, str] = {}

    async def fake_exec(*_args: Any, **kwargs: Any) -> Any:
        captured_env.update(kwargs["env"])
        return _FakeProcess(asyncio.StreamReader())

    monkeypatch.setattr(launcher, "_require_receiving_policy", lambda *_args: None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setenv(INSTANCE_ENV, "a" * 32)
    monkeypatch.setenv(REGISTRY_ENV, str(tmp_path / "inherited-registry"))
    monkeypatch.setenv("KEEP_INHERITED_ACP_VAR", "from-parent")

    explicit: dict[str, str] = {
        INSTANCE_ENV: "b" * 32,
        REGISTRY_ENV: str(tmp_path / "explicit-registry"),
        "KEEP_EXPLICIT_ACP_VAR": "from-arg",
    }
    if os.name == "nt":
        explicit["Copilot_Extensions_Daemon_Instance"] = "c" * 32
        explicit["copilot_extensions_daemon_registry"] = str(tmp_path / "mixed-registry")

    await launcher._spawn_child(["copilot", "--acp", "--stdio"], str(tmp_path), explicit)

    assert all(key.upper() != INSTANCE_ENV for key in captured_env)
    assert all(key.upper() != REGISTRY_ENV for key in captured_env)
    assert captured_env["KEEP_INHERITED_ACP_VAR"] == "from-parent"
    assert captured_env["KEEP_EXPLICIT_ACP_VAR"] == "from-arg"


def test_stderr_tail_is_empty_without_a_log(tmp_path: Path) -> None:
    assert stderr_tail(None) == ""
    assert stderr_tail(str(tmp_path / "missing.log")) == ""


@pytest.mark.parametrize("lines", [0, -1, -5])
def test_stderr_tail_returns_nothing_for_a_non_positive_line_count(
    tmp_path: Path, lines: int,
) -> None:
    log_path = tmp_path / "child-stderr.log"
    log_path.write_bytes(b"first\nsecond\n")
    assert stderr_tail(str(log_path), lines) == ""


def test_stderr_tail_strips_only_trailing_line_breaks(tmp_path: Path) -> None:
    log_path = tmp_path / "child-stderr.log"
    log_path.write_bytes(b"first\r\n  indented  \t\r\n\r\n\n")
    assert stderr_tail(str(log_path), 1) == "  indented  \t"
    assert stderr_tail(str(log_path)).splitlines() == ["first", "  indented  \t"]


class _FakeProcess:
    def __init__(self, stderr: asyncio.StreamReader) -> None:
        self.stderr = stderr


def _stderr_process(*chunks: bytes) -> tuple[Any, asyncio.StreamReader]:
    reader = asyncio.StreamReader()
    for chunk in chunks:
        reader.feed_data(chunk)
    return _FakeProcess(reader), reader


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


@pytest.mark.asyncio
async def test_existing_stderr_log_is_replaced_by_a_fresh_private_file(tmp_path: Path) -> None:
    log_path = tmp_path / "child-stderr.log"
    stale = b"a stale and much longer diagnostic from an earlier child\n"
    log_path.write_bytes(stale)
    if os.name == "posix":
        log_path.chmod(0o644)
    other_name = tmp_path / "hardlinked.log"
    try:
        os.link(log_path, other_name)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"hard links are unavailable here: {exc}")
    process, reader = _stderr_process(b"fresh\n")
    reader.feed_eof()
    capture_stderr(process, str(log_path))
    assert await finish_stderr_capture(process)
    assert log_path.read_bytes() == b"fresh\n"
    # Only the name was replaced: the earlier file's content is untouched.
    assert other_name.read_bytes() == stale
    if os.name == "posix":
        assert stat.S_IMODE(log_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(other_name.stat().st_mode) == 0o644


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


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as error:
        # Windows needs a privilege or Developer Mode to create symlinks.
        pytest.skip(f"symbolic links are unavailable here: {error}")


@pytest.mark.asyncio
async def test_stderr_log_never_writes_or_reads_through_a_symlink(tmp_path: Path) -> None:
    target = tmp_path / "victim.txt"
    target.write_bytes(b"keep me\n")
    if os.name == "posix":
        target.chmod(0o644)
    link = tmp_path / "child-stderr.log"
    _symlink_or_skip(link, target)
    refused = _open_in_daemon_thread(str(link))
    assert isinstance(refused, OSError)
    process, reader = _stderr_process(b"diagnostic\n")
    reader.feed_eof()
    capture_stderr(process, str(link))
    assert await finish_stderr_capture(process)
    assert target.read_bytes() == b"keep me\n"
    assert link.is_symlink()
    assert stderr_tail(str(link)) == ""
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o644
    dangling = tmp_path / "dangling.log"
    _symlink_or_skip(dangling, tmp_path / "created-through-link.txt")
    assert isinstance(_open_in_daemon_thread(str(dangling)), OSError)
    assert not (tmp_path / "created-through-link.txt").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows junctions")
def test_stderr_log_refuses_a_windows_junction(tmp_path: Path) -> None:
    import _winapi

    directory = tmp_path / "directory"
    directory.mkdir()
    (directory / "keep.txt").write_bytes(b"keep me\n")
    junction = tmp_path / "child-stderr.log"
    getattr(_winapi, "CreateJunction")(str(directory), str(junction))
    refused = _open_in_daemon_thread(str(junction))
    assert isinstance(refused, OSError)
    assert stderr_tail(str(junction)) == ""
    assert (directory / "keep.txt").read_bytes() == b"keep me\n"


def _swap_after_lstat(
    monkeypatch: pytest.MonkeyPatch, path: Path, swap: Callable[[], None],
) -> list[bool]:
    real_lstat = os.lstat
    swapped: list[bool] = []

    def lstat(candidate: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        result = real_lstat(candidate, *args, **kwargs)
        if not swapped and os.fspath(candidate) == str(path):
            swapped.append(True)
            swap()
        return result

    monkeypatch.setattr(os, "lstat", lstat)
    return swapped


def _link_over(tmp_path: Path, path: Path, target: Path) -> Callable[[], None]:
    staged = tmp_path / "staged-link"
    _symlink_or_skip(staged, target)
    return lambda: os.replace(staged, path)


def test_stderr_log_replacement_racing_the_check_never_reaches_the_link_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "victim.txt"
    target.write_bytes(b"keep me\n")
    log_path = tmp_path / "child-stderr.log"
    log_path.write_bytes(b"stale\n")
    swapped = _swap_after_lstat(monkeypatch, log_path, _link_over(tmp_path, log_path, target))
    fd = child_io._open_log(str(log_path))
    try:
        child_io._rewrite(fd, b"fresh\n")
    finally:
        os.close(fd)
    monkeypatch.undo()
    # The swapped-in link was removed by name and a fresh file created.
    assert swapped and not log_path.is_symlink()
    assert log_path.read_bytes() == b"fresh\n"
    assert target.read_bytes() == b"keep me\n"


def test_stderr_log_link_planted_after_the_unlink_refuses_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "victim.txt"
    target.write_bytes(b"keep me\n")
    log_path = tmp_path / "child-stderr.log"
    log_path.write_bytes(b"stale\n")
    plant = _link_over(tmp_path, log_path, target)
    real_unlink = os.unlink

    def unlink(candidate: Any, *args: Any, **kwargs: Any) -> None:
        real_unlink(candidate, *args, **kwargs)
        if os.fspath(candidate) == str(log_path):
            plant()

    monkeypatch.setattr(os, "unlink", unlink)
    with pytest.raises(FileExistsError):
        child_io._open_log(str(log_path))
    monkeypatch.undo()
    assert target.read_bytes() == b"keep me\n"


def test_stderr_tail_refuses_a_link_swapped_in_after_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "victim.txt"
    target.write_bytes(b"secret line\n")
    log_path = tmp_path / "child-stderr.log"
    log_path.write_bytes(b"diagnostic\n")
    _swap_after_lstat(monkeypatch, log_path, _link_over(tmp_path, log_path, target))
    assert stderr_tail(str(log_path)) == ""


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


@pytest.mark.asyncio
async def test_finish_waits_a_bounded_time_for_a_hung_log_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    real_rewrite = child_io._rewrite

    def hung_rewrite(fd: int, data: bytes) -> None:
        release.wait(30)
        real_rewrite(fd, data)

    monkeypatch.setattr(child_io, "_rewrite", hung_rewrite)
    log_path = tmp_path / "child-stderr.log"
    process, reader = _stderr_process(b"final line\n")
    reader.feed_eof()
    capture_stderr(process, str(log_path))
    started = time.monotonic()
    try:
        assert not await finish_stderr_capture(process, timeout=0.2)
        assert time.monotonic() - started < 2
        assert not child_io._flush_at_exit(0.1)
    finally:
        release.set()
    assert await asyncio.to_thread(child_io._flush_at_exit, 10)
    assert log_path.read_bytes() == b"final line\n"


@pytest.mark.asyncio
async def test_finish_cancels_only_a_drain_still_waiting_for_end_of_file(
    tmp_path: Path,
) -> None:
    finished, finished_reader = _stderr_process(b"done\n")
    finished_reader.feed_eof()
    capture_stderr(finished, str(tmp_path / "finished.log"))
    finished_drain = child_io._CAPTURES[finished][0]
    await _drains_finished()
    assert await finish_stderr_capture(finished)
    assert finished_drain.done() and not finished_drain.cancelled()

    # A grandchild still holding the pipe: the drain never sees end of file.
    held, _ = _stderr_process(b"partial\n")
    capture_stderr(held, str(tmp_path / "held.log"))
    held_drain = child_io._CAPTURES[held][0]
    assert await finish_stderr_capture(held, timeout=0.1)
    assert held_drain.cancelled()


_FRESH_PROCESS = """
import asyncio, subprocess, sys, time
from agent_procutil import no_window_kwargs
from agent_remote_driver.session_host import child_io

log, mode = sys.argv[1], sys.argv[2]
real_rewrite = child_io._rewrite

def slow_rewrite(fd, data):
    time.sleep(0.3)
    real_rewrite(fd, data)

child_io._rewrite = slow_rewrite

async def main():
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c",
        "import sys; sys.stderr.write('first' + chr(10)); sys.stderr.flush(); "
        "sys.stderr.write('final line' + chr(10))",
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        **no_window_kwargs(),
    )
    child_io.capture_stderr(proc, log)
    await proc.wait()
    if mode == "finish":
        assert await child_io.finish_stderr_capture(proc)
    else:
        # The final snapshot is submitted but the writer is still busy: only
        # the exit hook keeps the interpreter from discarding it.
        await asyncio.gather(*child_io._DRAINS)

asyncio.run(main())
"""


@pytest.mark.parametrize("mode", ["finish", "exit-hook"])
def test_final_stderr_snapshot_reaches_the_log_before_the_process_exits(
    tmp_path: Path, mode: str,
) -> None:
    from agent_procutil import no_window_kwargs

    log_path = tmp_path / "child-stderr.log"
    completed = subprocess.run(
        [sys.executable, "-c", _FRESH_PROCESS, str(log_path), mode],
        capture_output=True, timeout=60, check=False, **no_window_kwargs(),
    )
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    assert stderr_tail(str(log_path), 2).splitlines() == ["first", "final line"]


@pytest.mark.asyncio
async def test_run_host_flushes_the_child_stderr_log_before_returning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil._interpreter import physical_executable

    monkeypatch.setattr(launcher, "_require_receiving_policy", lambda *_args: None)
    monkeypatch.setattr(launcher, "apply_host_survival", lambda: None)
    monkeypatch.setattr(launcher, "_detach_stdio_from_frontend", lambda: None)
    # The physical interpreter: a Windows venv redirector would add a grandchild.
    interpreter = physical_executable(getattr(sys, "_base_executable", sys.executable))
    assert interpreter is not None
    real_rewrite = child_io._rewrite

    def slow_rewrite(fd: int, data: bytes) -> None:
        time.sleep(0.2)
        real_rewrite(fd, data)

    monkeypatch.setattr(child_io, "_rewrite", slow_rewrite)
    log_path = tmp_path / "child-stderr.log"
    await asyncio.wait_for(launcher.run_host(
        [interpreter, "-I", "-S", "-c", "import sys; sys.stderr.write('final line' + chr(10))"],
        cwd=str(tmp_path), state_file=tmp_path / "host.json",
        env={CHILD_STDERR_LOG_ENV: str(log_path)},
    ), 30)
    # No polling: the Host's teardown already stored the final snapshot.
    assert stderr_tail(str(log_path), 1) == "final line"
