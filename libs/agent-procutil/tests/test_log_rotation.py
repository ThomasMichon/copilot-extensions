"""Tests for shared bounded multi-segment daemon log rotation."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import agent_procutil as pu
from agent_procutil import log_rotation as lr


def test_rotate_live_log_noop_below_threshold(tmp_path: Path) -> None:
    log_path = tmp_path / "daemon.log"
    log_path.write_bytes(b"small\n")
    assert lr.rotate_live_log(log_path, max_bytes=64, backup_count=3, streams=()) is False
    assert log_path.read_bytes() == b"small\n"
    assert not (tmp_path / "daemon.log.1").exists()


def test_rotate_live_log_splits_and_bounds_multiple_backups(tmp_path: Path) -> None:
    log_path = tmp_path / "daemon.log"
    for cycle, payload in enumerate((b"1" * 40, b"2" * 40, b"3" * 40, b"4" * 40), start=1):
        log_path.write_bytes(payload)
        assert lr.rotate_live_log(log_path, max_bytes=32, backup_count=3, streams=()) is True
        assert log_path.stat().st_size == 0
        assert (tmp_path / "daemon.log.1").read_bytes() == payload[-32:]
        if cycle >= 2:
            assert (tmp_path / "daemon.log.2").exists()
        if cycle >= 3:
            assert (tmp_path / "daemon.log.3").exists()

    assert (tmp_path / "daemon.log.1").read_bytes() == b"4" * 32
    assert (tmp_path / "daemon.log.2").read_bytes() == b"3" * 32
    assert (tmp_path / "daemon.log.3").read_bytes() == b"2" * 32
    assert not (tmp_path / "daemon.log.4").exists()


def test_rotate_live_log_backup_count_zero_truncates_without_backup(tmp_path: Path) -> None:
    log_path = tmp_path / "daemon.log"
    (tmp_path / "daemon.log.1").write_bytes(b"old-1")
    (tmp_path / "daemon.log.2").write_bytes(b"old-2")
    log_path.write_bytes(b"x" * 100)
    assert lr.rotate_live_log(log_path, max_bytes=50, backup_count=0, streams=()) is True
    assert log_path.stat().st_size == 0
    assert not (tmp_path / "daemon.log.1").exists()
    assert not (tmp_path / "daemon.log.2").exists()


def test_rotate_live_log_prunes_surplus_backups_when_count_decreases(tmp_path: Path) -> None:
    log_path = tmp_path / "daemon.log"
    (tmp_path / "daemon.log.1").write_bytes(b"gen-1")
    (tmp_path / "daemon.log.2").write_bytes(b"gen-2")
    (tmp_path / "daemon.log.3").write_bytes(b"gen-3")
    log_path.write_bytes(b"N" * 80)
    assert lr.rotate_live_log(log_path, max_bytes=50, backup_count=1, streams=()) is True
    assert (tmp_path / "daemon.log.1").read_bytes() == b"N" * 50
    assert not (tmp_path / "daemon.log.2").exists()
    assert not (tmp_path / "daemon.log.3").exists()


def test_rotate_live_log_caps_oversized_tail_snapshot(tmp_path: Path) -> None:
    log_path = tmp_path / "daemon.log"
    log_path.write_bytes(b"A" * 80 + b"B" * 40)
    assert lr.rotate_live_log(log_path, max_bytes=60, backup_count=2, streams=()) is True
    assert (tmp_path / "daemon.log.1").read_bytes() == (b"A" * 20) + (b"B" * 40)
    assert log_path.stat().st_size == 0


def test_rotate_live_log_refuses_symlinks(tmp_path: Path) -> None:
    real = tmp_path / "real.log"
    real.write_bytes(b"x" * 100)
    link = tmp_path / "link.log"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks unavailable in this environment")

    assert lr.rotate_live_log(link, max_bytes=50, backup_count=2, streams=()) is False
    assert real.read_bytes() == b"x" * 100

    normal = tmp_path / "normal.log"
    normal.write_bytes(b"y" * 100)
    (tmp_path / "normal.log.1").symlink_to(real)
    (tmp_path / "normal.log.2").write_bytes(b"kept-2")
    (tmp_path / "normal.log.3").write_bytes(b"kept-3")
    assert lr.rotate_live_log(normal, max_bytes=50, backup_count=3, streams=()) is False
    assert normal.read_bytes() == b"y" * 100
    assert real.read_bytes() == b"x" * 100
    assert (tmp_path / "normal.log.2").read_bytes() == b"kept-2"
    assert (tmp_path / "normal.log.3").read_bytes() == b"kept-3"


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions check")
def test_rotate_live_log_keeps_backup_private_0600(tmp_path: Path) -> None:
    log_path = tmp_path / "daemon.log"
    log_path.write_bytes(b"secret" * 20)
    previous = os.umask(0o022)
    try:
        assert lr.rotate_live_log(log_path, max_bytes=50, backup_count=2, streams=()) is True
    finally:
        os.umask(previous)
    assert stat.S_IMODE((tmp_path / "daemon.log.1").stat().st_mode) == 0o600


def test_rotate_live_log_inherited_stdout_and_stderr_multiple_cycles(tmp_path: Path) -> None:
    log_path = tmp_path / "daemon.log"
    src_root = Path(__file__).resolve().parents[1] / "src"
    child_code = (
        "import pathlib, sys\n"
        "from agent_procutil.log_rotation import rotate_live_log\n"
        f"p = pathlib.Path({str(log_path)!r})\n"
        "sys.stdout.write('A' * 60 + '\\n'); sys.stdout.flush()\n"
        "sys.stderr.write('B' * 60 + '\\n'); sys.stderr.flush()\n"
        "assert rotate_live_log(p, max_bytes=100, backup_count=2) is True\n"
        "sys.stdout.write('C' * 60 + '\\n'); sys.stdout.flush()\n"
        "sys.stderr.write('D' * 60 + '\\n'); sys.stderr.flush()\n"
        "assert rotate_live_log(p, max_bytes=100, backup_count=2) is True\n"
        "sys.stdout.write('final-out\\n'); sys.stdout.flush()\n"
        "sys.stderr.write('final-err\\n'); sys.stderr.flush()\n"
    )
    env = {**os.environ, "PYTHONPATH": str(src_root)}
    with lr.open_append_daemon_log(log_path) as handle:
        proc = subprocess.run(  # noqa: S603
            [sys.executable, "-c", child_code],
            stdout=handle,
            stderr=handle,
            env=env,
            timeout=15,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    assert proc.returncode == 0
    assert log_path.read_text(encoding="utf-8") == "final-out\nfinal-err\n"
    assert (tmp_path / "daemon.log.1").exists()
    assert (tmp_path / "daemon.log.2").exists()
    assert b"D" * 60 in (tmp_path / "daemon.log.1").read_bytes()
    assert b"B" * 60 in (tmp_path / "daemon.log.2").read_bytes()


def test_launch_rotation_handles_oversized_file_and_windows_overlapping_incumbent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(lr.MAX_BYTES_ENV, "64")
    monkeypatch.setenv(lr.BACKUP_COUNT_ENV, "2")
    log_path = tmp_path / "agent-bridge.log"
    log_path.write_bytes(b"")

    if sys.platform == "win32":
        # While an incumbent daemon holds an open non-append handle on Windows,
        # launch-time rotation skips cleanly so the incumbent never writes NUL gaps.
        with log_path.open("r+b") as incumbent:
            incumbent.write(b"old" * 40)
            incumbent.flush()
            assert lr.rotate_daemon_log_before_open(log_path) is False
            assert not (tmp_path / "agent-bridge.log.1").exists()
            incumbent.write(b"incumbent-tail\n")
            incumbent.flush()
        raw = log_path.read_bytes()
        assert b"\x00" not in raw
        assert raw == (b"old" * 40) + b"incumbent-tail\n"

        # Once the incumbent exits and closes its handle, launch-time rotation succeeds.
        assert lr.rotate_daemon_log_before_open(log_path) is True
        with pu._open_daemon_log(str(log_path)) as fh:
            fh.write(b"fresh-header\n")
        assert log_path.read_bytes() == b"fresh-header\n"
        assert (tmp_path / "agent-bridge.log.1").read_bytes() == raw[-64:]
    else:
        log_path.write_bytes(b"old" * 40)
        with pu._open_daemon_log(str(log_path)) as fh:
            assert lr.rotate_open_daemon_log(log_path, fh) is True
            fh.write(b"fresh-header\n")
        assert log_path.read_bytes() == b"fresh-header\n"
        assert (tmp_path / "agent-bridge.log.1").read_bytes() == (b"old" * 40)[-64:]


def test_rotate_live_log_serializes_overlapping_rotations_and_preserves_new_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    log_path = tmp_path / "watchdog.log"
    log_path.write_bytes(b"G" * 80)
    entered = threading.Event()
    release = threading.Event()
    real_stage = lr._stage_tail_snapshot

    def slow_stage(path: Path, size: int, max_bytes: int) -> Path:
        staged = real_stage(path, size, max_bytes)
        entered.set()
        assert release.wait(timeout=5)
        return staged

    monkeypatch.setattr(lr, "_stage_tail_snapshot", slow_stage)
    results: list[bool] = []

    def worker() -> None:
        results.append(lr.rotate_live_log(log_path, max_bytes=64, backup_count=3, streams=()))

    first = threading.Thread(target=worker)
    first.start()
    assert entered.wait(timeout=5)

    # Overlapping rotation must yield immediately instead of duplicating backups.
    assert lr.rotate_live_log(log_path, max_bytes=64, backup_count=3, streams=()) is False
    release.set()
    first.join(timeout=5)
    assert results == [True]
    assert (tmp_path / "watchdog.log.1").read_bytes() == b"G" * 64
    assert not (tmp_path / "watchdog.log.2").exists()

    # Records appended after the first rotation survive a subsequent sweep below threshold.
    with log_path.open("ab") as fh:
        fh.write(b"fresh-record\n")
    assert lr.rotate_live_log(log_path, max_bytes=64, backup_count=3, streams=()) is False
    assert log_path.read_bytes() == b"fresh-record\n"


def test_rotate_live_log_require_stream_match_preserves_unowned_non_append_writer(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "primary.log"
    log_path.write_bytes(b"")
    with log_path.open("r+b") as owner_handle:
        owner_handle.write(b"P" * 100)
        owner_handle.flush()
        # A sibling process without an open descriptor to log_path must not truncate it.
        assert lr.rotate_live_log(
            log_path, max_bytes=64, backup_count=2, streams=(), require_stream_match=True,
        ) is False
        assert log_path.stat().st_size == 100
        assert not (tmp_path / "primary.log.1").exists()

        # The actual stream owner rotates and resets its own write offset cleanly.
        assert lr.rotate_live_log(
            log_path, max_bytes=64, backup_count=2, streams=(owner_handle,),
            require_stream_match=True,
        ) is True
        owner_handle.write(b"after\n")
        owner_handle.flush()
    assert log_path.read_bytes() == b"after\n"
    assert (tmp_path / "primary.log.1").read_bytes() == b"P" * 64


def test_overlapping_generations_atomic_append_has_no_nul_gaps_after_rotation(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "agent-bridge.log"
    with lr.open_append_daemon_log(log_path) as gen1, lr.open_append_daemon_log(log_path) as gen2:
        gen1.write(b"1" * 60)
        gen1.flush()
        gen2.write(b"2" * 60)
        gen2.flush()
        assert log_path.stat().st_size == 120

        # Generation 2 rotates while generation 1 still holds its independent capture handle.
        assert lr.rotate_live_log(
            log_path, max_bytes=64, backup_count=2, streams=(gen2,), require_stream_match=True,
        ) is True
        assert log_path.stat().st_size == 0

        gen1.write(b"gen1-after\n")
        gen1.flush()
        gen2.write(b"gen2-after\n")
        gen2.flush()

    raw = log_path.read_bytes()
    assert b"\x00" not in raw
    assert raw == b"gen1-after\ngen2-after\n"
    assert (tmp_path / "agent-bridge.log.1").read_bytes() == (b"1" * 4) + (b"2" * 60)


@pytest.mark.skipif(os.name != "posix", reason="POSIX fchmod cleanup check")
def test_stage_tail_closes_descriptor_when_fchmod_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_path = tmp_path / "daemon.log"
    log_path.write_bytes(b"Z" * 100)
    opened_fds: list[int] = []
    real_open = os.open

    def tracking_open(path: Any, flags: int, mode: int = 0o777) -> int:
        fd = real_open(path, flags, mode)
        if str(path).endswith(".1.tmp"):
            opened_fds.append(fd)
        return fd

    def failing_fchmod(fd: int, mode: int) -> None:
        raise PermissionError(1, "fchmod denied")

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "fchmod", failing_fchmod)
    assert lr.rotate_live_log(log_path, max_bytes=50, backup_count=2, streams=()) is False
    assert len(opened_fds) == 1
    with pytest.raises(OSError):
        os.fstat(opened_fds[0])
    assert not list(tmp_path.glob(".*.tmp"))


def test_append_and_rotate_log_raises_timeout_on_real_os_lock_contention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_path = tmp_path / "watchdog.log"
    log_path.write_bytes(b"existing\n")
    lock_path = tmp_path / ".watchdog.log.rotate.lock"
    monkeypatch.setattr(lr, "_LOCK_RETRY_DEADLINE_S", 0.05)

    # Hold the real OS advisory lock directly so _rotation_guard hits its real timeout path.
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0), 0o600)
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(TimeoutError, match="lock unavailable"):
            lr.append_and_rotate_log(log_path, b"new-record\n", max_bytes=32, backup_count=2)
    finally:
        try:
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    assert log_path.read_bytes() == b"existing\n"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing-conflict retry check")
def test_windows_concurrent_launch_retries_past_exclusive_rotation_handle(
    tmp_path: Path,
) -> None:
    import threading
    import time

    log_path = tmp_path / "agent-bridge.log"
    log_path.write_bytes(b"R" * 100)
    exclusive_fd = lr._open_exclusive_windows(log_path)
    assert exclusive_fd is not None
    opened: list[bytes] = []

    def release_after_delay() -> None:
        time.sleep(0.08)
        os.close(exclusive_fd)

    releaser = threading.Thread(target=release_after_delay)
    releaser.start()
    try:
        with lr.open_append_daemon_log(log_path) as handle:
            handle.write(b"concurrent-launch\n")
            handle.flush()
            opened.append(b"ok")
    finally:
        releaser.join(timeout=5)
    assert opened == [b"ok"]
    assert log_path.read_bytes().endswith(b"concurrent-launch\n")


def test_spawn_daemon_rotates_before_header_and_fails_open_on_rotation_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declared_mock_daemon: Any,
) -> None:
    import io
    from unittest.mock import Mock

    seen: list[bytes] = []

    def fake_popen(argv: Any, **kwargs: Any) -> Any:
        proc = Mock()
        proc.pid = 4242
        return proc

    import agent_procutil.daemon  # noqa: F401 -- import before monkeypatching subprocess.Popen

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setenv("COPILOT_EXTENSIONS_TEST_CONTAINED", "1")
    monkeypatch.setenv(lr.MAX_BYTES_ENV, "64")
    monkeypatch.setenv(lr.BACKUP_COUNT_ENV, "2")

    log_path = tmp_path / "svc.log"
    log_path.write_bytes(b"X" * 120)
    pu.spawn_daemon(["py"], cwd=tmp_path, log_path=log_path)
    seen.append(log_path.read_bytes())
    assert seen[0].startswith(b"20") and b"spawn_daemon" in seen[0]
    assert b"X" * 64 not in seen[0]
    assert (tmp_path / "svc.log.1").read_bytes() == b"X" * 64

    # Rotation OSError must fail open and still allow daemon launch.
    log_path2 = tmp_path / "svc2.log"
    log_path2.write_bytes(b"Y" * 120)
    monkeypatch.setattr(
        lr, "_stage_tail_from_fd", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")),
    )
    pu.spawn_daemon(["py"], cwd=tmp_path, log_path=log_path2)
    assert b"spawn_daemon" in log_path2.read_bytes()

    # Descriptor-free stream wrapper must never raise AttributeError in rotate_open_daemon_log.
    assert lr.rotate_open_daemon_log(log_path2, io.BytesIO()) is False


def test_env_configuration_falls_back_on_invalid_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(lr.MAX_BYTES_ENV, "-5")
    monkeypatch.setenv(lr.BACKUP_COUNT_ENV, "not-an-int")
    assert lr.configured_max_bytes(1234) == 1234
    assert lr.configured_backup_count(5) == 5

    monkeypatch.setenv(lr.MAX_BYTES_ENV, "4096")
    monkeypatch.setenv(lr.BACKUP_COUNT_ENV, "4")
    assert lr.configured_max_bytes() == 4096
    assert lr.configured_backup_count() == 4
