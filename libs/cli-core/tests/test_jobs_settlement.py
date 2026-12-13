"""Regression tests for PGID scan caching, receipt-projected reads, and scope settlement."""

from __future__ import annotations

import ctypes
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_cli_core import JobLedger, run_job_cli
from agent_cli_core import _job_models as jm
from agent_cli_core import jobs as jobs_mod


def test_procfs_pgid_liveness_scan_is_cached_across_replay_polls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_proc = tmp_path / "fake-proc"
    fake_proc.mkdir()
    for idx in range(5):
        d = fake_proc / str(1000 + idx)
        d.mkdir()
        pgid = 77777 if idx == 4 else 11111
        stat_line = f"{1000 + idx} (worker) S 1 {pgid} {pgid} 0 -1\n"
        (d / "stat").write_text(stat_line, encoding="utf-8")

    scan_count = [0]
    stat_files = sorted(fake_proc.glob("[0-9]*/stat"))

    def counting_iter() -> list[Path]:
        scan_count[0] += 1
        return stat_files

    pgid_exists = [True]

    def fake_killpg(pgid: int, sig: int) -> None:
        assert sig == 0
        if not pgid_exists[0] or pgid != 77777:
            raise ProcessLookupError(pgid)

    clock = [100.0]
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(jobs_mod, "_HAS_PROCFS", True)
    monkeypatch.setattr(jobs_mod, "_probe_wait_pid", lambda _pid, _cache: False)
    monkeypatch.setattr(jobs_mod, "_iter_procfs_stat_files", counting_iter)
    monkeypatch.setattr(os, "killpg", fake_killpg, raising=False)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    cache: dict[int, float] = {}
    for _ in range(10):
        assert jobs_mod._probe_scope_alive(77777, cache) is True
        clock[0] += 0.04
    # 10 polls across 400 ms (< 500 ms TTL) perform exactly 1 /proc scan.
    assert scan_count[0] == 1

    # Advancing past the 500 ms TTL performs exactly 1 fresh /proc scan.
    clock[0] += 0.20
    assert jobs_mod._probe_scope_alive(77777, cache) is True
    assert scan_count[0] == 2

    # Once the PGID vanishes from the kernel table, `killpg(pid, 0)` invalidates immediately
    # without scanning `/proc`.
    pgid_exists[0] = False
    assert jobs_mod._probe_scope_alive(77777, cache) is False
    assert scan_count[0] == 2
    assert -77777 not in cache


def test_unkeyed_job_projects_outcome_receipt_in_get_list_and_collect_without_rerunning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "state" / "jobs.sqlite3"
    ledger = JobLedger(db_path=db)
    effect_file = tmp_path / "unkeyed-effects.txt"
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    child_code = (
        "import pathlib; "
        "from agent_cli_core import record_emergent_artifact; "
        f"p = pathlib.Path({str(effect_file)!r}); "
        "p.write_text(str((int(p.read_text()) if p.exists() else 0) + 1)); "
        "print('unkeyed-stdout-ok'); "
        "assert record_emergent_artifact('pr', 'acme/repo#42')"
    )

    def fail_finalize(
        job_id: str, status: str, rc: int | None, ended_at: str | None = None
    ) -> None:
        raise sqlite3.OperationalError("simulated final SQLite update failure")

    monkeypatch.setattr(ledger, "_finalize_job_row", fail_finalize)
    with pytest.raises(sqlite3.OperationalError, match="simulated final SQLite update"):
        ledger.run_command(
            [sys.executable, "-c", child_code],
            environ={**os.environ, "PYTHONPATH": src_dir},
        )

    # Underlying SQLite row is still 'running' and job has NO idempotency_key.
    listed = ledger.list_jobs()
    assert len(listed) == 1
    job_id = listed[0].job_id
    raw_row = ledger._get_raw_job(job_id)
    assert raw_row is not None and raw_row.status == "running" and raw_row.ended_at is None
    assert raw_row.idempotency_key is None

    # `list_jobs()`, `get_job()`, and `collect()` project the sidecar receipt without mutating
    # SQLite or rerunning command effects.
    assert listed[0].status == "succeeded"
    assert listed[0].returncode == 0
    assert listed[0].ended_at is not None

    fetched = ledger.get_job(job_id)
    assert fetched is not None
    assert fetched.status == "succeeded" and fetched.returncode == 0
    assert fetched.ended_at is not None

    collected = ledger.collect(job_id)
    assert collected["ok"] is True
    assert isinstance(collected["job"], dict) and collected["job"]["status"] == "succeeded"
    assert "unkeyed-stdout-ok" in str(collected["stdout"])
    assert len(collected["artifacts"]) == 1  # type: ignore[arg-type]

    assert run_job_cli(["status", job_id, "--json"], db_path=db) == 0
    st_single = json.loads(capsys.readouterr().out)
    assert st_single["status"] == "succeeded" and st_single["returncode"] == 0

    assert run_job_cli(["status", "--json"], db_path=db) == 0
    st_list = json.loads(capsys.readouterr().out)
    assert st_list[0]["status"] == "succeeded"

    assert run_job_cli(["collect", job_id, "--json"], db_path=db) == 0
    col_cli = json.loads(capsys.readouterr().out)
    assert col_cli["ok"] is True and col_cli["job"]["status"] == "succeeded"
    assert int(effect_file.read_text(encoding="utf-8")) == 1

    # Also verify non-zero exit code projection for unkeyed failed jobs.
    with pytest.raises(sqlite3.OperationalError, match="simulated final SQLite update"):
        ledger.run_command([sys.executable, "-c", "import sys; sys.exit(5)"])
    failed_unkeyed = ledger.list_jobs()[0]
    assert failed_unkeyed.status == "failed" and failed_unkeyed.returncode == 5
    assert run_job_cli(["collect", failed_unkeyed.job_id, "--json"], db_path=db) == 1
    col_fail = json.loads(capsys.readouterr().out)
    assert col_fail["ok"] is False and col_fail["job"]["status"] == "failed"

    # `record-artifact --json` with invalid `--meta` returns a JSON failure envelope and exit 2.
    bad_rc = run_job_cli(
        ["record-artifact", "--kind", "pr", "--ref", "acme/repo#1", "--meta", "{", "--json"],
        db_path=db,
    )
    captured = capsys.readouterr()
    assert bad_rc == 2
    assert captured.err == ""
    bad_json = json.loads(captured.out)
    assert bad_json["ok"] is False and "Invalid --meta JSON" in str(bad_json["error"])


def test_posix_external_reaper_with_closed_sentinel_descendant_keeps_job_unsettled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "state" / "jobs.sqlite3"
    ledger = JobLedger(db_path=db)

    if sys.platform != "win32":
        desc_marker = tmp_path / "posix-desc-done.txt"
        desc_pid_file = tmp_path / "posix-desc.pid"
        desc_script = (
            "import pathlib, time; "
            "time.sleep(0.50); "
            f"pathlib.Path({str(desc_marker)!r}).write_text('finished')"
        )
        # Descendant uses `close_fds=True`, closing inherited `sentinel_w` immediately!
        root_script = (
            "import pathlib, subprocess, sys; "
            f"p = subprocess.Popen([sys.executable, '-c', {desc_script!r}], close_fds=True); "
            f"pathlib.Path({str(desc_pid_file)!r}).write_text(str(p.pid))"
        )
        cmd = [sys.executable, "-c", root_script]
        killpg_signals: list[tuple[int, int]] = []
        orig_killpg = os.killpg

        def spy_killpg(pgid: int, sig: int) -> None:
            if sig != 0:
                killpg_signals.append((pgid, sig))
            orig_killpg(pgid, sig)

        orig_settling = ledger._mark_settling

        def steal_reap_during_settling(jid: str) -> None:
            orig_settling(jid)
            raw = ledger._get_raw_job(jid)
            assert raw is not None and raw.pid is not None
            os.waitpid(raw.pid, 0)

        monkeypatch.setattr(os, "killpg", spy_killpg)
        monkeypatch.setattr(ledger, "_mark_settling", steal_reap_during_settling)
        with pytest.raises(ChildProcessError, match="Lost wait custody"):
            ledger.run_command(cmd, idempotency_key="posix-stolen-root")
        monkeypatch.setattr(ledger, "_mark_settling", orig_settling)

        # Unowned PGID was NEVER signaled, and outcome remains unsettled while descendant runs!
        assert killpg_signals == []
        stolen_row = ledger.get_job(ledger.list_jobs()[0].job_id)
        assert stolen_row is not None
        assert stolen_row.status == "running" and stolen_row.ended_at is None
        assert not ledger._outcome_receipt_path(stolen_row.job_id).exists()
        assert not desc_marker.exists()

        short_wait, _ = ledger.run_command(cmd, idempotency_key="posix-stolen-root", timeout=0.05)
        assert short_wait.status == "timed_out" and short_wait.ended_at is None

        settled, _ = ledger.run_command(cmd, idempotency_key="posix-stolen-root", timeout=3.0)
        assert settled.status == "failed" and settled.ended_at is not None
        assert desc_marker.is_file()
        return

    # Cross-platform deterministic test (runs on Windows too) verifying the POSIX branch of
    # `run_command` when an external reaper steals wait custody while a closed-sentinel
    # descendant remains alive in the PGID.
    desc_alive = [True]
    killpg_non_zero: list[tuple[int, int]] = []

    class _FakePosixPopen:
        def __init__(self, *_a: object, **_kw: object) -> None:
            self.pid = 654321
            self.returncode: int | None = None

        def wait(self, timeout: float | None = None) -> int:
            return 0

    r1, w1 = os.pipe()
    r2, w2 = os.pipe()
    r3, w3 = os.pipe()
    # Close `w1` (sentinel writer) and `w3` (exec_err writer) immediately to model a child
    # whose descendant closed `sentinel_w` (`close_fds=True`) while continuing to run!
    os.close(w1)
    os.close(w3)
    pipes = iter([(r1, -1), (r2, w2), (r3, -1)])
    orig_write = os.write

    def fake_write(fd: int, data: bytes | memoryview) -> int:
        if fd == w2:
            return len(data)
        return orig_write(fd, data)

    orig_close = os.close

    def safe_close(fd: int) -> None:
        if fd >= 0:
            orig_close(fd)

    def fake_waitid(*_a: object) -> object:
        raise ChildProcessError()

    def fake_killpg(pgid: int, sig: int) -> None:
        if sig != 0:
            killpg_non_zero.append((pgid, sig))
            return
        if not desc_alive[0]:
            raise ProcessLookupError(pgid)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(jobs_mod, "_require_posix_sigchld_default", lambda: None)
    monkeypatch.setattr(os, "pipe", lambda: next(pipes))
    monkeypatch.setattr(os, "set_inheritable", lambda _fd, _inh: None)
    monkeypatch.setattr(os, "write", fake_write)
    monkeypatch.setattr(os, "close", safe_close)
    monkeypatch.setattr(subprocess, "Popen", _FakePosixPopen)
    monkeypatch.setattr(os, "P_PID", 1, raising=False)
    monkeypatch.setattr(os, "WEXITED", 4, raising=False)
    monkeypatch.setattr(os, "WNOWAIT", 0x01000000, raising=False)
    monkeypatch.setattr(os, "waitid", fake_waitid, raising=False)
    monkeypatch.setattr(os, "killpg", fake_killpg, raising=False)
    monkeypatch.setattr(jobs_mod, "_HAS_PROCFS", False)
    monkeypatch.setattr(jobs_mod, "_probe_wait_pid", lambda _pid, _c: False)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda c, *a, **k: subprocess.CompletedProcess(
            c, 0, stdout=("S\n" if desc_alive[0] else ""), stderr=""
        ),
    )

    sim_cmd = ["simulated-posix-cmd"]
    with pytest.raises(ChildProcessError, match="Lost wait custody"):
        ledger.run_command(sim_cmd, idempotency_key="sim-posix-stolen")

    assert killpg_non_zero == []
    sim_job = ledger.list_jobs()[0]
    assert sim_job.status == "running" and sim_job.ended_at is None
    assert not ledger._outcome_receipt_path(sim_job.job_id).exists()

    short_sim, _ = ledger.run_command(sim_cmd, idempotency_key="sim-posix-stolen", timeout=0.05)
    assert short_sim.status == "timed_out" and short_sim.ended_at is None

    desc_alive[0] = False
    settled_sim, _ = ledger.run_command(sim_cmd, idempotency_key="sim-posix-stolen", timeout=2.0)
    assert settled_sim.status == "failed" and settled_sim.ended_at is not None


def test_windows_exited_root_live_descendant_and_failed_or_unknown_drain_retains_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "state" / "jobs.sqlite3"
    ledger = JobLedger(db_path=db)

    if sys.platform == "win32":
        # Real Windows Job Object test: root spawns a live descendant and exits immediately;
        # `TerminateJobObject` fails during initial drain + cleanup while `ActiveProcesses > 0`.
        desc_pid_file = tmp_path / "win-desc.pid"
        root_code = (
            "import pathlib, subprocess, sys; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(0.65)']); "
            f"pathlib.Path({str(desc_pid_file)!r}).write_text(str(p.pid))"
        )
        win_cmd = [sys.executable, "-c", root_code]
        fail_drain = [True]
        orig_term = jm._WindowsJobScope.terminate_and_close

        def flaky_terminate(self: jm._WindowsJobScope, timeout_seconds: float = 5.0) -> None:
            if fail_drain[0]:
                raise OSError("simulated TerminateJobObject drain failure")
            orig_term(self, timeout_seconds)

        monkeypatch.setattr(jm._WindowsJobScope, "terminate_and_close", flaky_terminate)
        with pytest.raises(OSError, match="simulated TerminateJobObject drain failure"):
            ledger.run_command(win_cmd, idempotency_key="win-exited-root-live-desc")

        row = ledger.list_jobs()[0]
        assert row.pid is not None
        # Root has already exited, yet descendant is still live inside the retained Windows Job!
        for _ in range(20):
            if not jobs_mod.pid_is_alive(row.pid):
                break
            time.sleep(0.02)
        assert jobs_mod.pid_is_alive(row.pid) is False
        assert row.status == "running" and row.ended_at is None
        assert not ledger._outcome_receipt_path(row.job_id).exists()
        assert row.job_id in jm._RETAINED_WIN_JOBS
        assert jm._RETAINED_WIN_JOBS[row.job_id]._handle != 0

        # While drain continues to fail and descendant is still active, replay stays nonterminal.
        short_rep, _ = ledger.run_command(
            win_cmd, idempotency_key="win-exited-root-live-desc", timeout=0.05
        )
        assert short_rep.status == "timed_out" and short_rep.ended_at is None
        assert ledger.get_job(row.job_id).status == "running"  # type: ignore[union-attr]

        # Once drain succeeds (or descendant exits) and `ActiveProcesses == 0`, replay settles!
        fail_drain[0] = False
        settled_rep, _ = ledger.run_command(
            win_cmd, idempotency_key="win-exited-root-live-desc", timeout=3.0
        )
        assert settled_rep.status == "failed" and settled_rep.ended_at is not None
        assert row.job_id not in jm._RETAINED_WIN_JOBS

    # Cross-platform deterministic verification of BOTH failed drain (`ActiveProcesses == 1`)
    # and unknown drain (`QueryInformationJobObject` failing -> `None`) with exited root!
    def run_sim_win_mode(mode: str) -> None:
        active_count: list[int | None] = [1 if mode == "active-descendant" else None]
        closed_handles: list[int] = []
        allow_terminate = [False]

        class _MockK32:
            @staticmethod
            def CreateJobObjectW(_sec: object, _name: object) -> int:
                return 4242

            @staticmethod
            def SetInformationJobObject(*_a: object) -> int:
                return 1

            @staticmethod
            def AssignProcessToJobObject(*_a: object) -> int:
                return 1

            @staticmethod
            def TerminateJobObject(_h: object, _c: int) -> int:
                if not allow_terminate[0]:
                    return 0
                active_count[0] = 0
                return 1

            @staticmethod
            def QueryInformationJobObject(
                _h: object, _k: int, ptr: object, size: int, ret_ptr: object
            ) -> int:
                if active_count[0] is None:
                    return 0
                obj_attr = "_obj"
                getattr(ptr, obj_attr).ActiveProcesses = active_count[0]
                getattr(ret_ptr, obj_attr).value = size
                return 1

            @staticmethod
            def CloseHandle(h: object) -> int:
                closed_handles.append(int(getattr(h, "value", 0) or 0))
                return 1

        class _MockNtdll:
            @staticmethod
            def NtResumeProcess(_h: object) -> int:
                return 0

        class _ExitedRootPopen:
            def __init__(self, *_a: object, **_kw: object) -> None:
                self.pid = 888001
                self._handle = 999001
                self.returncode: int | None = 0

            def wait(self, timeout: float | None = None) -> int:
                return 0

            def poll(self) -> int:
                return 0

            def kill(self) -> None:
                pass

        fake_dll = SimpleNamespace(kernel32=_MockK32(), ntdll=_MockNtdll())
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(ctypes, "windll", fake_dll, raising=False)
        monkeypatch.setattr(subprocess, "Popen", _ExitedRootPopen)
        monkeypatch.setattr(jobs_mod, "pid_is_alive", lambda _pid: False)
        monkeypatch.setattr(jobs_mod, "_pid_is_alive", jobs_mod.pid_is_alive)

        key = f"sim-win-{mode}"
        cmd_m = ["sim-win-cmd", mode]
        with pytest.raises(OSError, match="TerminateJobObject"):
            ledger.run_command(cmd_m, idempotency_key=key)

        rec_m = next(j for j in ledger.list_jobs() if j.idempotency_key == key)
        assert rec_m.status == "running" and rec_m.ended_at is None
        assert not ledger._outcome_receipt_path(rec_m.job_id).exists()
        assert closed_handles == []
        assert rec_m.job_id in jm._RETAINED_WIN_JOBS

        short_m, _ = ledger.run_command(cmd_m, idempotency_key=key, timeout=0.05)
        assert short_m.status == "timed_out" and short_m.ended_at is None
        assert closed_handles == []

        allow_terminate[0] = True
        settled_m, _ = ledger.run_command(cmd_m, idempotency_key=key, timeout=2.0)
        assert settled_m.status == "failed" and settled_m.ended_at is not None
        assert closed_handles == [4242]
        assert rec_m.job_id not in jm._RETAINED_WIN_JOBS
        monkeypatch.undo()

    for mode_name in ("active-descendant", "unknown-accounting"):
        run_sim_win_mode(mode_name)


def test_windows_separate_process_replay_waits_for_retained_job_settlement(
    tmp_path: Path,
) -> None:
    db = tmp_path / "state" / "jobs.sqlite3"
    ledger = JobLedger(db_path=db)
    src_dir = str(Path(__file__).resolve().parents[1] / "src")

    if sys.platform == "win32":
        ready_marker = tmp_path / "cross-win-ready.json"
        allow_drain_file = tmp_path / "allow-win-drain.txt"
        done_file = tmp_path / "owner-exit.txt"
        desc_script = "import time; time.sleep(1.5)"
        root_script = (
            "import subprocess, sys; "
            f"subprocess.Popen([sys.executable, '-c', {desc_script!r}])"
        )
        target_cmd = [sys.executable, "-c", root_script]
        owner_driver = "\n".join(
            (
                "import json, pathlib, sys, time",
                f"sys.path.insert(0, {src_dir!r})",
                "from agent_cli_core import JobLedger, _job_models as jm",
                f"allow = pathlib.Path({str(allow_drain_file)!r})",
                "orig = jm._WindowsJobScope.terminate_and_close",
                "def gated_term(self, timeout_seconds=5.0):",
                "    if not allow.exists():",
                "        raise OSError('simulated cross-proc drain failure')",
                "    return orig(self, timeout_seconds)",
                "jm._WindowsJobScope.terminate_and_close = gated_term",
                f"led = JobLedger(db_path=pathlib.Path({str(db)!r}))",
                "try:",
                f"    led.run_command({target_cmd!r}, idempotency_key='cross-win-key')",
                "except OSError:",
                "    pass",
                "jid = led.list_jobs()[0].job_id",
                f"pathlib.Path({str(ready_marker)!r}).write_text(json.dumps({{'job_id': jid}}))",
                f"stop = pathlib.Path({str(done_file)!r})",
                "while not stop.exists():",
                "    time.sleep(0.05)",
            )
        )
        owner_proc = subprocess.Popen([sys.executable, "-c", owner_driver])
        try:
            for _ in range(80):
                if ready_marker.is_file():
                    break
                time.sleep(0.05)
            assert ready_marker.is_file()
            jid = str(json.loads(ready_marker.read_text("utf-8"))["job_id"])

            # Separate-process replay sees retained OS lock held while descendant runs!
            short_cross, _ = ledger.run_command(
                target_cmd, idempotency_key="cross-win-key", timeout=0.08
            )
            assert short_cross.status == "timed_out" and short_cross.ended_at is None
            live_cross = ledger.get_job(jid)
            assert live_cross is not None and live_cross.status == "running"

            # Allow owner's retained Job to drain; separate-process replay now observes `failed`!
            allow_drain_file.write_text("go", encoding="utf-8")
            settled_cross, _ = ledger.run_command(
                target_cmd, idempotency_key="cross-win-key", timeout=5.0
            )
            assert settled_cross.status == "failed" and settled_cross.ended_at is not None
        finally:
            done_file.write_text("stop", encoding="utf-8")
            owner_proc.wait(timeout=5.0)
        return

    # On POSIX, verify `transfer_to_retained()` preserves cross-process lock visibility until
    # `retained.release(remove_file=True)` runs!
    lock_file = ledger._active_lock_path("job-transfer-check")
    orig_lock = jm._ActiveJobLock.acquire("job-transfer-check", lock_file)
    transferred = orig_lock.transfer_to_retained()
    orig_lock.release(remove_file=False)
    probe_code = (
        f"import pathlib, sys; sys.path.insert(0, {src_dir!r}); "
        "from agent_cli_core._job_models import _ActiveJobLock; "
        f"p = pathlib.Path({str(lock_file)!r}); "
        "print(_ActiveJobLock.probe_state('job-transfer-check', p))"
    )
    out = subprocess.check_output([sys.executable, "-c", probe_code], text=True).strip()
    assert out == "held"
    transferred.release(remove_file=True)
    assert not lock_file.exists()


def test_overlapping_retained_windows_job_probes_serialize_and_close_handle_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    close_calls: list[int] = []
    terminate_calls: list[int] = []
    settled_calls: list[int] = []
    barrier = threading.Barrier(6)

    class _SlowCloseK32:
        @staticmethod
        def TerminateJobObject(h: object, _c: int) -> int:
            terminate_calls.append(int(getattr(h, "value", 0) or 0))
            time.sleep(0.03)
            return 1

        @staticmethod
        def QueryInformationJobObject(
            _h: object, _k: int, ptr: object, size: int, ret_ptr: object
        ) -> int:
            time.sleep(0.02)
            obj_attr = "_obj"
            getattr(ptr, obj_attr).ActiveProcesses = 0
            getattr(ret_ptr, obj_attr).value = size
            return 1

        @staticmethod
        def CloseHandle(h: object) -> int:
            close_calls.append(int(getattr(h, "value", 0) or 0))
            return 1

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=_SlowCloseK32()), raising=False)

    scope = jm._WindowsJobScope(7777)
    jm._retain_windows_job(
        "job-overlap-1",
        scope,
        on_settled=lambda: settled_calls.append(1),
    )

    def worker(_i: int) -> bool | None:
        barrier.wait(timeout=3.0)
        return jm._probe_retained_windows_job("job-overlap-1", retry_terminate=True)

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(worker, range(6)))

    # Handle 7777 was terminated and closed AT MOST ONCE across 6 racing threads!
    assert close_calls == [7777]
    assert terminate_calls == [7777]
    assert settled_calls == [1]
    assert False in outcomes
    assert all(res in (False, None) for res in outcomes)
    assert "job-overlap-1" not in jm._RETAINED_WIN_JOBS
