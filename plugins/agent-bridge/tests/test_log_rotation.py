"""Tests for periodic and watchdog-triggered native log rotation in agent-bridge."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from agent_procutil import log_rotation as proc_lr

from agent_bridge import elevated, install_paths, log_rotation, watchdog


def test_rotate_native_logs_splits_owned_stdout_stderr_and_watchdog_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_dir = tmp_path / "install"
    config_dir = tmp_path / "config"
    install_dir.mkdir()
    config_dir.mkdir()
    monkeypatch.setattr(install_paths, "install_dir", lambda: install_dir)
    monkeypatch.setattr(install_paths, "effective_config_dir", lambda: config_dir)
    monkeypatch.setattr(elevated, "is_subdaemon", lambda: False)

    out_log = install_dir / "agent-bridge.log"
    err_log = install_dir / "agent-bridge-err.log"
    wd_log = config_dir / "agent-bridge-watchdog.log"
    out_log.write_bytes(b"O" * 120)
    err_log.write_bytes(b"E" * 120)
    wd_log.write_bytes(b"W" * 120)

    with out_log.open("r+b") as out_h, err_log.open("r+b") as err_h:
        out_h.seek(120)
        err_h.seek(120)
        rotated = log_rotation.rotate_native_logs(
            max_bytes=64, backup_count=2, streams=iter((out_h, err_h)),
        )
        assert set(rotated) == {out_log.resolve(), err_log.resolve(), wd_log.resolve()}
        for path, marker in ((out_log, b"O"), (err_log, b"E"), (wd_log, b"W")):
            assert path.stat().st_size == 0
            assert path.with_name(f"{path.name}.1").read_bytes() == marker * 64
        out_h.write(b"next-out\n")
        out_h.flush()
    assert out_log.read_bytes() == b"next-out\n"


def test_elevated_subdaemon_uses_real_effective_config_dir_and_never_rotates_primary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_dir = tmp_path / "install"
    elevated_dir = install_dir / "elevated"
    install_dir.mkdir()
    elevated_dir.mkdir()
    # Exercise real install_paths + elevated.is_subdaemon() resolution (no mocked elevated_dir).
    monkeypatch.setenv(install_paths.INSTALL_DIR_ENV, str(install_dir))
    monkeypatch.setenv(install_paths.CONFIG_DIR_ENV, str(elevated_dir))
    monkeypatch.setattr(elevated, "is_process_elevated", lambda: True)
    assert elevated.is_subdaemon() is True

    primary_out = install_dir / "agent-bridge.log"
    primary_err = install_dir / "agent-bridge-err.log"
    elev_log = elevated_dir / "elevated-daemon.log"
    elev_wd = elevated_dir / "agent-bridge-watchdog.log"
    primary_out.write_bytes(b"")
    primary_err.write_bytes(b"")
    elev_log.write_bytes(b"L" * 120)
    elev_wd.write_bytes(b"W" * 120)

    # Primary holds non-append descriptors; elevated subdaemon owns only elevated-daemon.log.
    with primary_out.open("r+b") as p_out, primary_err.open("r+b") as p_err, elev_log.open(
        "r+b",
    ) as e_out:
        p_out.write(b"P" * 120)
        p_out.flush()
        p_err.write(b"R" * 120)
        p_err.flush()
        e_out.seek(120)

        rotated = log_rotation.rotate_native_logs(max_bytes=64, backup_count=2, streams=(e_out,))
        assert set(rotated) == {elev_log.resolve(), elev_wd.resolve()}
        assert primary_out.stat().st_size == 120
        assert primary_err.stat().st_size == 120
        assert not (install_dir / "agent-bridge.log.1").exists()
        assert not (install_dir / "agent-bridge-err.log.1").exists()
        assert not (elevated_dir / "elevated").exists()

        # Primary keeps writing cleanly with zero NUL gaps.
        p_out.write(b"tail\n")
        p_out.flush()
        e_out.write(b"elev-next\n")
        e_out.flush()

    assert primary_out.read_bytes() == (b"P" * 120) + b"tail\n"
    assert elev_log.read_bytes() == b"elev-next\n"
    assert (elevated_dir / "elevated-daemon.log.1").read_bytes() == b"L" * 64
    assert (elevated_dir / "agent-bridge-watchdog.log.1").read_bytes() == b"W" * 64


def test_watchdog_append_during_periodic_snapshot_is_never_discarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    monkeypatch.setenv(install_paths.INSTALL_DIR_ENV, str(tmp_path))
    monkeypatch.setenv(install_paths.CONFIG_DIR_ENV, str(tmp_path))
    monkeypatch.setenv(proc_lr.MAX_BYTES_ENV, "80")
    monkeypatch.setenv(proc_lr.BACKUP_COUNT_ENV, "2")

    wd_log = tmp_path / "agent-bridge-watchdog.log"
    wd_log.write_bytes(b"{" + b"x" * 90 + b"}\n")

    entered_snapshot = threading.Event()
    release_snapshot = threading.Event()
    real_stage = proc_lr._stage_tail_snapshot

    def slow_stage(path: Path, size: int, max_bytes: int) -> Path:
        staged = real_stage(path, size, max_bytes)
        entered_snapshot.set()
        assert release_snapshot.wait(timeout=5)
        return staged

    monkeypatch.setattr(proc_lr, "_stage_tail_snapshot", slow_stage)

    sweep_thread = threading.Thread(
        target=lambda: log_rotation.rotate_native_logs(max_bytes=80, backup_count=2, streams=()),
    )
    sweep_thread.start()
    assert entered_snapshot.wait(timeout=5)

    write_done = threading.Event()

    def write_worker() -> None:
        watchdog._write_event({"time_ns": 99, "pid": 7, "event": "emergency", "detail": "keep"})
        write_done.set()

    writer_thread = threading.Thread(target=write_worker)
    writer_thread.start()
    # Writer must wait for the rotation guard rather than appending between snapshot & truncate.
    assert not write_done.wait(timeout=0.05)

    release_snapshot.set()
    sweep_thread.join(timeout=5)
    writer_thread.join(timeout=5)
    assert write_done.is_set()

    combined = wd_log.read_bytes() + (tmp_path / "agent-bridge-watchdog.log.1").read_bytes()
    assert b'"event": "emergency"' in combined
    assert b'"event": "emergency"' in wd_log.read_bytes()


def test_maybe_rotate_native_logs_throttles_within_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(install_paths, "effective_config_dir", lambda: tmp_path)
    monkeypatch.setattr(elevated, "is_subdaemon", lambda: False)
    monkeypatch.setattr(log_rotation, "_last_sweep_at", None)

    out_log = tmp_path / "agent-bridge.log"
    out_log.write_bytes(b"A" * 100)
    with out_log.open("r+b") as out_h:
        out_h.seek(100)
        first = log_rotation.maybe_rotate_native_logs(
            min_interval_seconds=300.0, now=1000.0, max_bytes=64, backup_count=2,
            streams=(out_h,),
        )
        assert first == [out_log.resolve()]
        assert out_log.stat().st_size == 0

        out_h.write(b"B" * 100)
        out_h.flush()
        skipped = log_rotation.maybe_rotate_native_logs(
            min_interval_seconds=300.0, now=1100.0, max_bytes=64, backup_count=2,
            streams=(out_h,),
        )
        assert skipped == []
        assert out_log.stat().st_size == 100

        second = log_rotation.maybe_rotate_native_logs(
            min_interval_seconds=300.0, now=1305.0, max_bytes=64, backup_count=2,
            streams=(out_h,),
        )
        assert second == [out_log.resolve()]
    assert (tmp_path / "agent-bridge.log.1").read_bytes() == b"B" * 64
    assert (tmp_path / "agent-bridge.log.2").read_bytes() == b"A" * 64


def test_watchdog_write_event_rotates_oversized_watchdog_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(install_paths, "effective_config_dir", lambda: tmp_path)
    monkeypatch.setenv(proc_lr.MAX_BYTES_ENV, "80")
    monkeypatch.setenv(proc_lr.BACKUP_COUNT_ENV, "2")

    wd_log = tmp_path / "agent-bridge-watchdog.log"
    wd_log.write_bytes(b"{" + b"x" * 70 + b"}\n")
    watchdog._write_event({"time_ns": 1, "pid": 42, "event": "probe", "detail": "ok"})

    assert wd_log.stat().st_size == 0
    backup = tmp_path / "agent-bridge-watchdog.log.1"
    assert backup.is_file()
    assert b'"event": "probe"' in backup.read_bytes()


def test_live_reap_loop_rotates_when_not_ready_and_when_reaper_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import app as app_mod
    from agent_bridge import db as db_mod
    from agent_bridge.models import ServiceConfig

    calls: list[int] = []
    reap_calls: list[int] = []
    tick_done = asyncio.Event()

    def fake_rotate(*, rotate_capture: bool = True, can_rotate_capture: Any = None) -> list[Path]:
        calls.append(len(calls) + 1)
        if len(calls) >= 2:
            tick_done.set()
        return []

    def failing_reap(self: Any, now: float | None = None) -> int:
        reap_calls.append(len(reap_calls) + 1)
        raise RuntimeError("synthetic db reap failure")

    monkeypatch.setattr(log_rotation, "run_periodic_log_rotation_step", fake_rotate)
    monkeypatch.setattr(db_mod, "LIVE_SESSION_STALE_SECONDS", 0.02)
    monkeypatch.setattr(db_mod.Database, "reap_stale_live_sessions", failing_reap)

    real_sleep = asyncio.sleep

    async def fast_sleep(delay: float) -> None:
        await real_sleep(0.01 if delay >= 1.0 else delay)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    cfg = ServiceConfig(
        bind="127.0.0.1", port=0, db_path=str(tmp_path / "sessions.db"),
        enable_credential_relay=False,
    )
    app = app_mod.create_app(config=cfg, token="test-token")  # noqa: S106
    app.state.publish_on_ready = False
    app.state.background_readiness = True

    async def exercise() -> None:
        async with app_mod._lifespan(app):
            # Keep maintenance unready on the first tick, then ready with failing DB reaper.
            app.state.cold_recovery_ready = False
            await real_sleep(0.05)
            assert len(calls) >= 1
            assert reap_calls == []

            app.state.cold_recovery_ready = True
            await asyncio.wait_for(tick_done.wait(), timeout=2.0)
            await real_sleep(0.05)
            assert len(calls) >= 2
            assert len(reap_calls) >= 1

    asyncio.run(exercise())


def test_capture_rotation_safe_enables_promoted_passive_and_blocks_live_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zdd import process_exit, routing

    monkeypatch.setattr(elevated, "is_subdaemon", lambda: False)
    own_pid = 22222
    prev_pid = 11111
    prev_alive = [True]

    monkeypatch.setattr(
        process_exit,
        "observe_original_exit",
        lambda pid, start: (not prev_alive[0]) if pid == prev_pid else True,
    )

    # Unpromoted passive successor: routing still points to predecessor -> blocked.
    monkeypatch.setattr(
        routing,
        "read_table",
        lambda _root: {"active": {"pid": prev_pid, "port": 40001}},
    )
    assert log_rotation.capture_rotation_safe(tmp_path, pid=own_pid, bound_port=40002) is False

    # Promoted passive successor whose predecessor failed drain and is still alive -> blocked.
    monkeypatch.setattr(
        routing,
        "read_table",
        lambda _root: {
            "active": {"pid": own_pid, "port": 40002},
            "previous": {"pid": prev_pid, "port": 40001, "process_start_time": "100"},
        },
    )
    assert log_rotation.capture_rotation_safe(tmp_path, pid=own_pid, bound_port=40002) is False

    # Once predecessor exit is confirmed, promoted passive successor enables capture rotation.
    prev_alive[0] = False
    assert log_rotation.capture_rotation_safe(tmp_path, pid=own_pid, bound_port=40002) is True

    # Legacy previous entry without process_start_time: blocked when live/unobservable,
    # enabled once conservative read-only liveness confirms absence.
    monkeypatch.setattr(
        routing,
        "read_table",
        lambda _root: {
            "active": {"pid": own_pid, "port": 40002},
            "previous": {"pid": prev_pid, "port": 40001},
        },
    )
    monkeypatch.setattr(log_rotation, "_pid_confirmed_absent", lambda _pid: False)
    assert log_rotation.capture_rotation_safe(tmp_path, pid=own_pid, bound_port=40002) is False
    monkeypatch.setattr(log_rotation, "_pid_confirmed_absent", lambda _pid: True)
    assert log_rotation.capture_rotation_safe(tmp_path, pid=own_pid, bound_port=40002) is True


def test_diagnostic_logs_inventory_discovers_elevated_daemon_logs_and_backups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import diagnostic_logs

    elev_dir = tmp_path / "elevated"
    elev_dir.mkdir()
    elev_log = elev_dir / "elevated-daemon.log"
    elev_bak = elev_dir / "elevated-daemon.log.1"
    elev_log.write_bytes(b"active\n")
    elev_bak.write_bytes(b"backup\n")
    monkeypatch.setenv(install_paths.INSTALL_DIR_ENV, str(tmp_path))
    monkeypatch.setenv(install_paths.CONFIG_DIR_ENV, str(elev_dir))

    report = diagnostic_logs.inventory()
    native = report["logs"][1]
    assert any("elevated-daemon.log*" in loc for loc in native["locations"])
    assert str(elev_log.resolve()) in native["existing"]
    assert str(elev_bak.resolve()) in native["existing"]
