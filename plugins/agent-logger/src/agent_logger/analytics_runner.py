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
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_procutil import JobHandle, no_window_kwargs, spawn_sync_in_kill_on_close_job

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


def _terminate_tree(proc: subprocess.Popen[bytes], job: JobHandle | None) -> None:
    """Terminate *proc* and every descendant before returning or releasing locks."""
    if job is not None:
        try:
            job.terminate_and_wait(_CLEANUP_RESERVE_SECONDS)
        finally:
            job.close()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
        return

    deadline = time.monotonic() + _CLEANUP_RESERVE_SECONDS
    if sys.platform != "win32":
        pgid = proc.pid
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            pass
        grace_delta = min(3.0, max(0.1, _CLEANUP_RESERVE_SECONDS / 2.0))
        grace_end = min(deadline, time.monotonic() + grace_delta)
        try:
            proc.wait(timeout=max(0.05, grace_end - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
        # Wait briefly for every remaining member of our dedicated process group
        # (a wrapper can exit on SIGTERM while a SIGTERM-ignoring descendant survives).
        group_alive = True
        while time.monotonic() < grace_end:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                group_alive = False
                break
            except OSError:
                group_alive = False
                break
            time.sleep(0.05)
        if group_alive or proc.poll() is None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                pass
            remaining = max(0.1, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                pass
            while time.monotonic() < deadline:
                try:
                    os.killpg(pgid, 0)
                except (ProcessLookupError, OSError):
                    break
                time.sleep(0.05)
        return

    try:
        proc.terminate()
    except OSError:
        pass
    grace = min(3.0, max(0.1, _CLEANUP_RESERVE_SECONDS / 2.0))
    try:
        proc.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
        remaining = max(0.1, deadline - time.monotonic())
        try:
            proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            pass


def _run_owned_process_tree(
    argv: list[str], *, timeout: int
) -> subprocess.CompletedProcess[str]:
    """Run *argv* headlessly in a kill-on-close job/process group and settle the full tree.

    Redirects stdout/stderr to temporary files rather than pipes so descendants
    retaining inherited handles cannot stall timeout cleanup on Windows.
    """
    with (
        tempfile.TemporaryFile() as out_fh,
        tempfile.TemporaryFile() as err_fh,
    ):
        extra: dict[str, Any] = {}
        if os.name != "nt":
            extra["start_new_session"] = True
        job: JobHandle | None = None
        proc, job = spawn_sync_in_kill_on_close_job(
            argv,
            require_job=(os.name == "nt"),
            allow_breakaway=False,
            stdin=subprocess.DEVNULL,
            stdout=out_fh,
            stderr=err_fh,
            **no_window_kwargs(),
            **extra,
        )
        deadline = time.monotonic() + timeout
        try:
            returncode = proc.wait(timeout=timeout)
            # Even after the direct wrapper exits cleanly, settle any lingering
            # descendants in the dedicated POSIX process group within `timeout`
            # (or kill them on expiry) so no child outlives the analytics lock.
            if sys.platform != "win32":
                pgid = proc.pid
                while True:
                    try:
                        os.killpg(pgid, 0)
                    except (ProcessLookupError, OSError):
                        break
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    time.sleep(0.05)
            elif job is not None:
                job.terminate_and_wait(_CLEANUP_RESERVE_SECONDS)
                job.close()
                job = None
        except BaseException:
            _terminate_tree(proc, job)
            job = None
            raise
        finally:
            if job is not None:
                job.close()
        out_fh.seek(0)
        err_fh.seek(0)
        stdout = out_fh.read(_MAX_CAPTURE_READ_BYTES).decode("utf-8", errors="replace")
        stderr = err_fh.read(_MAX_CAPTURE_READ_BYTES).decode("utf-8", errors="replace")
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)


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
        except (OSError, subprocess.TimeoutExpired) as exc:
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
    except (OSError, subprocess.TimeoutExpired) as exc:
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
