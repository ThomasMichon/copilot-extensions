"""Config-driven, single-writer JSON-only analytics runner and post-compile trigger.

``agent-logger`` emits only structured JSON datasets (``daily/``, ``rollups/``,
and atomic ``<reports_dir>/latest.json``). Downstream HTML dashboards or custom
reporters plug in via the optional ``analytics.on_complete`` post-compile
trigger (either a headless command argv or a Windows Scheduled Task trigger).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_procutil import JobHandle, no_window_kwargs, spawn_sync_in_kill_on_close_job
from agent_procutil.owned_process import (
    OwnedCleanupError,
    _observe_unreaped,
    _require_posix_execution_support,
    _retire_posix_group,
    _zombie_only_group,
)

from agent_logger.aggregate_machine import default_machine_identity
from agent_logger.analytics_daily import compile_daily_analytics
from agent_logger.analytics_pricing import load_rate_card
from agent_logger.analytics_report import build_report
from agent_logger.config import Config
from agent_logger.sync.lock import sync_lock

ANALYTICS_RUN_SCHEMA = "agent-logger.analytics-run"
ANALYTICS_RUN_VERSION = 1
_CLEANUP_RESERVE_SECONDS = 10.0
_MAX_CAPTURE_READ_BYTES = 16 * 1024

_TOKEN_RE = re.compile(r"\{([a-z_]+)\}")
_ALLOWED_TOKENS = frozenset({
    "corpus_root",
    "out_dir",
    "reports_dir",
    "latest_json",
    "rate_card",
    "compare_cutoff",
    "min_turns",
    "timezone",
})

_SubprocessRunner = Callable[..., subprocess.CompletedProcess[str]]


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _expand_trigger_argv(template_argv: list[str], tokens: dict[str, str | None]) -> list[str]:
    """Expand allowlisted ``{token}`` placeholders per argv element without shell parsing."""
    expanded: list[str] = []
    for raw in template_argv:
        def _replace(match: re.Match[str]) -> str:
            key = match.group(1)
            if key not in _ALLOWED_TOKENS:
                raise ValueError(
                    f"unknown analytics.on_complete placeholder '{{{key}}}' "
                    f"(allowed: {', '.join(sorted(_ALLOWED_TOKENS))})"
                )
            val = tokens.get(key)
            if val is None:
                raise ValueError(
                    f"analytics.on_complete placeholder '{{{key}}}' is not configured"
                )
            return val

        expanded.append(_TOKEN_RE.sub(_replace, raw))
    return expanded


def _windows_job_active_processes(job: JobHandle) -> int:
    """Return ``ActiveProcesses`` in Windows *job* via ``QueryInformationJobObject``."""
    if sys.platform != "win32":  # pragma: no cover - Windows only
        return 0
    import ctypes
    from ctypes import wintypes

    class _JobBasicAccounting(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_int64),
            ("TotalKernelTime", ctypes.c_int64),
            ("ThisPeriodTotalUserTime", ctypes.c_int64),
            ("ThisPeriodTotalKernelTime", ctypes.c_int64),
            ("TotalPageFaultCount", ctypes.c_uint32),
            ("TotalProcesses", ctypes.c_uint32),
            ("ActiveProcesses", ctypes.c_uint32),
            ("TotalTerminatedProcesses", ctypes.c_uint32),
        ]

    handle = job.handle
    if not handle:
        return 0
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.QueryInformationJobObject.restype = wintypes.BOOL
    accounting = _JobBasicAccounting()
    returned = wintypes.DWORD()
    if not kernel.QueryInformationJobObject(
        handle, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), ctypes.byref(returned)
    ):
        raise ctypes.WinError()
    return int(accounting.ActiveProcesses)


def _run_windows_job_tree(
    argv: list[str], *, timeout: int
) -> subprocess.CompletedProcess[str]:
    """Run *argv* in a Windows Job, wait for all descendants within *timeout*, else kill+fail."""
    with (
        tempfile.TemporaryFile() as out_fh,
        tempfile.TemporaryFile() as err_fh,
    ):
        job: JobHandle | None = None
        proc, job = spawn_sync_in_kill_on_close_job(
            argv,
            require_job=True,
            allow_breakaway=False,
            stdin=subprocess.DEVNULL,
            stdout=out_fh,
            stderr=err_fh,
            **no_window_kwargs(),
        )
        deadline = time.monotonic() + float(timeout)
        retained_cleanup = False
        try:
            returncode = proc.wait(timeout=float(timeout))
            if job is not None:
                while _windows_job_active_processes(job) > 0:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    time.sleep(min(0.05, remaining))
        except BaseException as exc:
            if job is not None:
                owned_job = job

                def _retry_windows_cleanup(retry_deadline: float) -> None:
                    rem = max(0.05, retry_deadline - time.monotonic())
                    if owned_job.handle:
                        owned_job.terminate_and_wait(rem)
                    rem2 = max(0.05, retry_deadline - time.monotonic())
                    proc.wait(timeout=rem2)

                try:
                    _retry_windows_cleanup(time.monotonic() + _CLEANUP_RESERVE_SECONDS)
                except BaseException as cleanup_exc:
                    retained_cleanup = True
                    raise OwnedCleanupError(
                        proc,
                        owned_job,
                        cleanup_retry=_retry_windows_cleanup,
                        phase="job-retire",
                        cause=cleanup_exc,
                        process_settlement="unconfirmed",
                        job_settlement="unconfirmed",
                    ) from exc
                job = None
            raise
        finally:
            if job is not None and not retained_cleanup:
                job.close()
        out_fh.seek(0)
        err_fh.seek(0)
        stdout = out_fh.read(_MAX_CAPTURE_READ_BYTES).decode("utf-8", errors="replace")
        stderr = err_fh.read(_MAX_CAPTURE_READ_BYTES).decode("utf-8", errors="replace")
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)


def _posix_group_is_empty(proc: subprocess.Popen[bytes]) -> bool:
    """Return True only when *proc*'s dedicated POSIX group has no live members.

    Requires *proc* to remain unreaped so its PID/PGID cannot be recycled.
    Uses ``_zombie_only_group`` on Darwin and ``/proc/<pid>/stat`` on Linux.
    """
    if sys.platform == "darwin":
        return _zombie_only_group(proc)
    pgid = proc.pid
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return False
    for entry in proc_root.iterdir():
        name = entry.name
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            stat_text = (entry / "stat").read_text(encoding="ascii", errors="replace")
        except OSError:
            continue
        _, sep, tail = stat_text.rpartition(") ")
        if not sep:
            continue
        fields = tail.split()
        if len(fields) < 3:
            continue
        state = fields[0]
        try:
            pgrp = int(fields[2])
        except ValueError:
            continue
        if pgrp != pgid:
            continue
        if pid != proc.pid or state not in {"Z", "X", "x"}:
            return False
    return True


def _settle_posix_group_unreaped(proc: subprocess.Popen[bytes]) -> None:
    """Retire *proc*'s dedicated POSIX process group before reaping *proc*."""
    def _settle_until(deadline: float) -> None:
        _retire_posix_group(proc)
        while not _posix_group_is_empty(proc):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("POSIX process group still has active members")
            time.sleep(min(0.05, remaining))
        remaining = max(0.1, deadline - time.monotonic())
        proc.wait(timeout=remaining)

    try:
        _settle_until(time.monotonic() + _CLEANUP_RESERVE_SECONDS)
    except BaseException as exc:
        raise OwnedCleanupError(
            proc,
            cleanup_retry=_settle_until,
            phase="posix-group-retire",
            cause=exc,
            process_settlement="unconfirmed",
            job_settlement="unconfirmed",
        ) from exc


def _run_posix_owned_tree(
    argv: list[str], *, timeout: int
) -> subprocess.CompletedProcess[str]:
    """Run *argv* in a dedicated POSIX session/group, keeping leader unreaped until empty."""
    _require_posix_execution_support()
    with (
        tempfile.TemporaryFile() as out_fh,
        tempfile.TemporaryFile() as err_fh,
    ):
        proc, _ = spawn_sync_in_kill_on_close_job(
            argv,
            require_job=False,
            allow_breakaway=False,
            stdin=subprocess.DEVNULL,
            stdout=out_fh,
            stderr=err_fh,
            start_new_session=True,
            **no_window_kwargs(),
        )
        deadline = time.monotonic() + float(timeout)
        try:
            while True:
                exited = _observe_unreaped(proc) is not None
                if exited and _posix_group_is_empty(proc):
                    returncode = proc.wait(timeout=2.0)
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                time.sleep(min(0.05, remaining))
        except BaseException:
            if proc.returncode is None:
                _settle_posix_group_unreaped(proc)
            raise
        out_fh.seek(0)
        err_fh.seek(0)
        stdout = out_fh.read(_MAX_CAPTURE_READ_BYTES).decode("utf-8", errors="replace")
        stderr = err_fh.read(_MAX_CAPTURE_READ_BYTES).decode("utf-8", errors="replace")
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)


def _run_owned_process_tree(
    argv: list[str], *, timeout: int
) -> subprocess.CompletedProcess[str]:
    """Run *argv* headlessly with full process-tree settlement.

    - On Windows, waits for all descendants in the owned Job to exit within
      *timeout* (never interrupting working children prematurely) and terminates
      + raises ``TimeoutExpired`` if unfinished work outlives *timeout*.
    - On POSIX, keeps the group leader unreaped (``WNOWAIT``) while waiting for
      all process-group descendants (including redirected-output children) to
      finish within *timeout*, retiring the group before reaping on expiry.
    """
    if sys.platform == "win32":
        return _run_windows_job_tree(argv, timeout=timeout)
    return _run_posix_owned_tree(argv, timeout=timeout)


def _plan_post_compile_trigger(
    on_complete: dict[str, Any],
    tokens: dict[str, str | None],
    *,
    skip_trigger: bool = False,
    platform_name: str | None = None,
) -> dict[str, Any]:
    mode = str(on_complete["mode"])
    if skip_trigger:
        return {"mode": mode, "status": "skipped_by_flag"}
    if mode == "none":
        return {"mode": "none", "status": "skipped"}
    if mode == "command":
        argv = _expand_trigger_argv(list(on_complete["command"]), tokens)
        return {
            "mode": "command",
            "status": "planned",
            "command": argv,
            "timeout_seconds": int(on_complete["timeout_seconds"]),
        }
    eff_platform = platform_name if platform_name is not None else sys.platform
    task_name = str(on_complete["task_name"])
    return {
        "mode": "scheduled_task",
        "status": "planned" if eff_platform == "win32" else "unsupported_platform",
        "task_name": task_name,
        "command": ["schtasks.exe", "/Run", "/TN", task_name],
        "timeout_seconds": min(int(on_complete["timeout_seconds"]), 60),
    }


def _invoke_trigger(
    argv: list[str],
    *,
    timeout: int,
    runner: _SubprocessRunner | None,
) -> subprocess.CompletedProcess[str]:
    if runner is not None:
        return runner(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **no_window_kwargs(),
        )
    return _run_owned_process_tree(argv, timeout=timeout)


def _settle_or_reraise_cleanup_error(exc: OwnedCleanupError) -> None:
    """Attempt bounded cleanup settlement on *exc*; re-raise *exc* if still unconfirmed."""
    try:
        exc.retry_cleanup(deadline=time.monotonic() + _CLEANUP_RESERVE_SECONDS)
    except BaseException:
        raise exc from None


def _run_post_compile_trigger(
    on_complete: dict[str, Any],
    tokens: dict[str, str | None],
    *,
    runner: _SubprocessRunner | None = None,
    platform_name: str | None = None,
) -> dict[str, Any]:
    mode = str(on_complete["mode"])
    if mode == "none":
        return {"mode": "none", "status": "skipped"}

    eff_platform = platform_name if platform_name is not None else sys.platform
    timeout = int(on_complete["timeout_seconds"])
    t0 = time.monotonic()

    if mode == "command":
        argv = _expand_trigger_argv(list(on_complete["command"]), tokens)
        try:
            proc = _invoke_trigger(argv, timeout=timeout, runner=runner)
        except OwnedCleanupError as exc:
            _settle_or_reraise_cleanup_error(exc)
            return {
                "mode": "command",
                "status": "error",
                "command": argv,
                "elapsed_seconds": round(time.monotonic() - t0, 2),
                "error": f"{exc} (settled on retry)",
            }
        except (OSError, subprocess.SubprocessError) as exc:
            return {
                "mode": "command",
                "status": "error",
                "command": argv,
                "elapsed_seconds": round(time.monotonic() - t0, 2),
                "error": str(exc),
            }
        elapsed = round(time.monotonic() - t0, 2)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            return {
                "mode": "command",
                "status": "error",
                "command": argv,
                "returncode": proc.returncode,
                "elapsed_seconds": elapsed,
                "error": detail[:1000],
            }
        return {
            "mode": "command",
            "status": "ok",
            "command": argv,
            "returncode": 0,
            "elapsed_seconds": elapsed,
        }

    # mode == "scheduled_task"
    task_name = str(on_complete["task_name"])
    if eff_platform != "win32":
        return {
            "mode": "scheduled_task",
            "status": "error",
            "task_name": task_name,
            "elapsed_seconds": round(time.monotonic() - t0, 2),
            "error": f"scheduled_task trigger is Windows-only (platform={eff_platform})",
        }
    argv = ["schtasks.exe", "/Run", "/TN", task_name]
    try:
        proc = _invoke_trigger(argv, timeout=min(timeout, 60), runner=runner)
    except OwnedCleanupError as exc:
        _settle_or_reraise_cleanup_error(exc)
        return {
            "mode": "scheduled_task",
            "status": "error",
            "task_name": task_name,
            "elapsed_seconds": round(time.monotonic() - t0, 2),
            "error": f"{exc} (settled on retry)",
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "mode": "scheduled_task",
            "status": "error",
            "task_name": task_name,
            "elapsed_seconds": round(time.monotonic() - t0, 2),
            "error": str(exc),
        }
    elapsed = round(time.monotonic() - t0, 2)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return {
            "mode": "scheduled_task",
            "status": "error",
            "task_name": task_name,
            "returncode": proc.returncode,
            "elapsed_seconds": elapsed,
            "error": detail[:1000],
        }
    return {
        "mode": "scheduled_task",
        "status": "ok",
        "task_name": task_name,
        "returncode": 0,
        "elapsed_seconds": elapsed,
    }


def run_configured_analytics(
    cfg: Config,
    *,
    force_host: bool = False,
    skip_trigger: bool = False,
    dry_run: bool = False,
    machine_name: str | None = None,
    runner: _SubprocessRunner | None = None,
    platform_name: str | None = None,
) -> dict[str, Any]:
    """Run (or dry-run plan) single-writer JSON analytics compile + latest.json + trigger."""
    if not cfg.analytics_enabled:
        return {
            "schema": ANALYTICS_RUN_SCHEMA,
            "version": ANALYTICS_RUN_VERSION,
            "status": "skipped_disabled",
            "dry_run": dry_run,
        }

    current_host = machine_name or cfg.machine_name or default_machine_identity().name
    writer_host = cfg.analytics_writer_host
    if writer_host and not force_host and current_host.casefold() != writer_host.casefold():
        return {
            "schema": ANALYTICS_RUN_SCHEMA,
            "version": ANALYTICS_RUN_VERSION,
            "status": "skipped_wrong_host",
            "dry_run": dry_run,
            "current_host": current_host,
            "writer_host": writer_host,
        }

    # Validate config eagerly before taking the lock or mutating anything.
    on_complete = cfg.analytics_on_complete
    min_turns = cfg.analytics_min_turns
    tz_name = cfg.analytics_timezone
    corpus_root = cfg.analytics_corpus_root
    out_dir = cfg.analytics_out_dir
    reports_dir = cfg.analytics_reports_dir
    rate_card_path = cfg.analytics_rate_card
    compare_cutoff = cfg.analytics_compare_cutoff
    latest_json_path = reports_dir / "latest.json"

    tokens: dict[str, str | None] = {
        "corpus_root": str(corpus_root.resolve()),
        "out_dir": str(out_dir.resolve()),
        "reports_dir": str(reports_dir.resolve()),
        "latest_json": str(latest_json_path.resolve()),
        "rate_card": str(rate_card_path.resolve()) if rate_card_path is not None else None,
        "compare_cutoff": compare_cutoff,
        "min_turns": str(min_turns),
        "timezone": tz_name,
    }

    if dry_run:
        trigger_plan = _plan_post_compile_trigger(
            on_complete,
            tokens,
            skip_trigger=skip_trigger,
            platform_name=platform_name,
        )
        return {
            "schema": ANALYTICS_RUN_SCHEMA,
            "version": ANALYTICS_RUN_VERSION,
            "status": "dry_run",
            "dry_run": True,
            "current_host": current_host,
            "writer_host": writer_host,
            "corpus_root": str(corpus_root),
            "out_dir": str(out_dir),
            "reports_dir": str(reports_dir),
            "latest_json": str(latest_json_path),
            "rate_card": str(rate_card_path) if rate_card_path is not None else None,
            "compare_cutoff": compare_cutoff,
            "min_turns": min_turns,
            "timezone": tz_name,
            "trigger_plan": trigger_plan,
        }

    lock_path = cfg.home / cfg.analytics_lock_name
    with sync_lock(lock_path, timeout=0, wait=False) as acquired:
        if not acquired:
            return {
                "schema": ANALYTICS_RUN_SCHEMA,
                "version": ANALYTICS_RUN_VERSION,
                "status": "skipped_busy",
                "lock_path": str(lock_path),
            }

        if not corpus_root.is_dir():
            raise FileNotFoundError(f"analytics corpus_root does not exist: {corpus_root}")
        rate_card = load_rate_card(rate_card_path) if rate_card_path is not None else None

        t_daily = time.monotonic()
        daily_summary = compile_daily_analytics(
            out_dir=out_dir,
            corpus_root=corpus_root,
            rate_card=rate_card,
            tz_name=tz_name,
        )
        daily_elapsed = round(time.monotonic() - t_daily, 2)

        t_report = time.monotonic()
        latest_report = build_report(
            out_dir,
            compare_cutoff=compare_cutoff,
            rate_card=rate_card,
            min_turns=min_turns,
        )
        _atomic_write_json(latest_json_path, latest_report)
        report_elapsed = round(time.monotonic() - t_report, 2)

        if skip_trigger:
            trigger_result: dict[str, Any] = {
                "mode": on_complete["mode"],
                "status": "skipped_by_flag",
            }
        else:
            trigger_result = _run_post_compile_trigger(
                on_complete,
                tokens,
                runner=runner,
                platform_name=platform_name,
            )

        status = "trigger_failed" if trigger_result.get("status") == "error" else "ok"
        return {
            "schema": ANALYTICS_RUN_SCHEMA,
            "version": ANALYTICS_RUN_VERSION,
            "status": status,
            "current_host": current_host,
            "out_dir": str(out_dir),
            "latest_json": str(latest_json_path),
            "daily_elapsed_seconds": daily_elapsed,
            "report_elapsed_seconds": report_elapsed,
            "daily_summary": {
                "sessions_scanned": daily_summary.get("sessions_scanned"),
                "sessions_included": daily_summary.get("sessions_included"),
                "cache_hits": daily_summary.get("cache_hits"),
                "cache_misses": daily_summary.get("cache_misses"),
                "files_written": daily_summary.get("files_written"),
                "errors": daily_summary.get("errors", []),
            },
            "trigger": trigger_result,
        }
