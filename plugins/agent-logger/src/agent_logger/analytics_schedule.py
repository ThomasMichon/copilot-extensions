"""Native headless Windows Scheduled Task reconciliation for ``agent-logger analytics run``.

Uses a version-agnostic ``pythonw.exe`` launcher (``<home>/bin/fleet-analytics-task.py``)
with ``agent_procutil.spawn_sync_in_kill_on_close_job`` and ``no_window_kwargs()``
so PowerShell ``ConsoleHost`` / ``conhost.exe`` (and Win32 ``0xE9`` console-title
pipe failures) never enter the scheduled execution path.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path, PureWindowsPath
from typing import Any

from agent_logger.application_start import (
    _atomic_write_text,
    _default_roots,
    _is_access_denied,
    _norm_win_path,
    _ps_quote,
    _run_ps,
    _Runner,
    desired_logon_type,
    resolve_slot_pythonw,
)
from agent_logger.config import load_config
from agent_logger.scheduling import analytics_scheduled_task

_ANALYTICS_TASK_BASE_NAME = "Agent Logger Fleet Analytics"

_ANALYTICS_LAUNCHER_TEMPLATE = (
    '"""Version-agnostic headless Windows Scheduled Task runner for agent-logger analytics."""\n'
    '''from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import re
import signal
import subprocess
import time

from agent_procutil import JobHandle, no_window_kwargs, spawn_sync_in_kill_on_close_job

_MAX_LOG_BYTES = 5 * 1024 * 1024
_WORK_TIMEOUT_SECONDS: float = __WORK_TIMEOUT_SECONDS__
_CLEANUP_RESERVE_SECONDS: float = 15.0
_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,255}$")


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rotate_log(log_path: Path) -> None:
    try:
        if log_path.is_file() and log_path.stat().st_size >= _MAX_LOG_BYTES:
            backup = log_path.with_suffix(log_path.suffix + ".1")
            os.replace(log_path, backup)
    except OSError:
        pass


def _resolve_python(home: Path) -> Path:
    marker = home / "current-version"
    version = marker.read_text(encoding="utf-8-sig").strip()
    if not version or not _VERSION_RE.fullmatch(version) or ".." in version:
        raise RuntimeError(f"invalid agent-logger current-version: {version!r}")
    slot = home / "versions" / version
    for candidate in (
        slot / ".venv" / "Scripts" / "python.exe",
        slot / "Scripts" / "python.exe",
        slot / ".venv" / "bin" / "python",
        slot / "bin" / "python",
    ):
        if candidate.is_file():
            return candidate
    raise RuntimeError(f"agent-logger runtime interpreter not found in {slot}")


def _terminate_tree(proc: subprocess.Popen[bytes], job: JobHandle | None) -> bool:
    """Terminate *proc*/Job with bounded retry; return True only when confirmed empty."""
    if job is not None:
        for _attempt in range(2):
            try:
                job.terminate_and_wait(_CLEANUP_RESERVE_SECONDS)
            except (OSError, TimeoutError):
                continue
            try:
                proc.wait(timeout=2.0)
                return True
            except subprocess.TimeoutExpired:
                return False
        return False
    deadline = time.monotonic() + _CLEANUP_RESERVE_SECONDS
    if os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
    else:
        try:
            proc.terminate()
        except OSError:
            pass
    grace = min(5.0, max(0.1, _CLEANUP_RESERVE_SECONDS / 2.0))
    try:
        proc.wait(timeout=grace)
        return True
    except subprocess.TimeoutExpired:
        pass
    if proc.poll() is None:
        if os.name != "nt":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        else:
            try:
                proc.kill()
            except OSError:
                pass
        remaining = max(0.1, deadline - time.monotonic())
        try:
            proc.wait(timeout=remaining)
            return True
        except subprocess.TimeoutExpired:
            return False
    return True


def main() -> int:
    home = Path(__file__).resolve().parent.parent
    logs_dir = home / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / "fleet-analytics.log"
    _rotate_log(log_path)
    with log_path.open("a", encoding="utf-8") as stream:
        stream.write(f"[{_now_utc()}] start\\n")
        stream.flush()
        job: JobHandle | None = None
        retained_cleanup = False
        try:
            python_exe = _resolve_python(home)
            env = {
                k: v for k, v in os.environ.items()
                if k.upper() not in {"PYTHONPATH", "PYTHONHOME"}
            }
            env["PYTHONUTF8"] = "1"
            env["AGENT_LOGGER_HOME"] = str(home)
            extra: dict[str, object] = {}
            if os.name != "nt":
                extra["start_new_session"] = True
            proc, job = spawn_sync_in_kill_on_close_job(
                [str(python_exe), "-I", "-B", "-u", "-X", "utf8", "-m",
                 "agent_logger", "analytics", "run"],
                require_job=(os.name == "nt"),
                allow_breakaway=False,
                cwd=str(home),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=subprocess.STDOUT,
                **no_window_kwargs(),
                **extra,
            )
            try:
                returncode = proc.wait(timeout=_WORK_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                stream.write(
                    f"[{_now_utc()}] timeout after {_WORK_TIMEOUT_SECONDS:g}s; "
                    f"terminating job/process pid={proc.pid}\\n"
                )
                stream.flush()
                settled = _terminate_tree(proc, job)
                if settled:
                    job = None
                    stream.write(f"[{_now_utc()}] exit=124 (timed out, tree settled)\\n")
                    stream.flush()
                    return 124
                retained_cleanup = True
                stream.write(
                    f"[{_now_utc()}] exit=125 (timed out, cleanup unconfirmed; job retained)\\n"
                )
                stream.flush()
                return 125
            stream.write(f"[{_now_utc()}] exit={returncode}\\n")
            stream.flush()
            return returncode
        except Exception as exc:
            stream.write(f"[{_now_utc()}] error={exc}\\n")
            stream.flush()
            return 1
        finally:
            if job is not None and not retained_cleanup:
                job.close()


if __name__ == "__main__":
    raise SystemExit(main())
'''
)


def analytics_task_name_for_root(home: Path) -> str:
    """Return the Windows Scheduled Task name for analytics under ``home``."""
    norm = _norm_win_path(home)
    for default in _default_roots():
        if norm == _norm_win_path(default):
            return _ANALYTICS_TASK_BASE_NAME
    digest = hashlib.sha256(str(home).lower().encode("utf-8")).hexdigest()[:12]
    return f"{_ANALYTICS_TASK_BASE_NAME} - {digest}"


def write_analytics_task_launcher(home: Path, *, work_timeout_seconds: int) -> Path:
    """Atomically write ``<home>/bin/fleet-analytics-task.py`` and ensure ``logs/`` exists."""
    launcher = home / "bin" / "fleet-analytics-task.py"
    (home / "logs").mkdir(parents=True, exist_ok=True)
    clamped = max(60, int(work_timeout_seconds))
    content = _ANALYTICS_LAUNCHER_TEMPLATE.replace(
        "__WORK_TIMEOUT_SECONDS__", f"{clamped}.0"
    )
    _atomic_write_text(launcher, content)
    return launcher


def desired_analytics_task_action(
    home: Path, *, pythonw: Path | None = None
) -> tuple[str, str]:
    """Return ``(execute, arguments)`` for the headless Python analytics task."""
    launcher = home / "bin" / "fleet-analytics-task.py"
    exe = pythonw if pythonw is not None else resolve_slot_pythonw(home)
    return str(exe), f'-I -B -X utf8 "{launcher}"'


def _win_basename(path_text: str) -> str:
    return PureWindowsPath(path_text).name.lower() if path_text else ""


def _matches_analytics_root_action(execute: str, arguments: str, root: Path) -> bool:
    exe_name = _win_basename(execute)
    args_norm = arguments.strip()
    launcher_py = root / "bin" / "fleet-analytics-task.py"
    launcher_ps1 = root / "bin" / "fleet-analytics-task.ps1"
    if exe_name in {"pythonw.exe", "python.exe"}:
        if re.fullmatch(
            r'-I(?:\s+-B)?(?:\s+-X\s+utf8)?\s+"' + re.escape(str(launcher_py)) + r'"',
            args_norm,
            re.IGNORECASE,
        ):
            return True
    # Also recognize legacy conhost.exe --headless pwsh.exe ... fleet-analytics-task.ps1
    # so opted-in hosts can migrate cleanly to the pythonw.exe launcher.
    if exe_name == "conhost.exe":
        if re.fullmatch(
            r'--headless\s+"[^"]+[\\/](?:pwsh|powershell)\.exe"'
            r"(?:\s+(?:-NoProfile|-NonInteractive|-WindowStyle\s+Hidden"
            r"|-ExecutionPolicy\s+Bypass))*"
            r'\s+-File\s+"'
            + re.escape(str(launcher_ps1))
            + r'"',
            args_norm,
            re.IGNORECASE,
        ):
            return True
    return False


def is_owned_analytics_task_action(
    execute: str,
    arguments: str,
    *,
    home: Path,
    legacy_home: Path | None = None,
) -> bool:
    """Return True if ``(execute, arguments)`` belongs to this install's analytics task."""
    if not execute:
        return False
    if _matches_analytics_root_action(execute, arguments, home):
        return True
    if legacy_home is not None and _norm_win_path(legacy_home) != _norm_win_path(home):
        if _matches_analytics_root_action(execute, arguments, legacy_home):
            return True
    return False


def _query_analytics_task(
    task_name: str, *, runner: _Runner = subprocess.run
) -> dict[str, Any] | None:
    quoted_name = _ps_quote(task_name)
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$tasks = @(Get-ScheduledTask -ErrorAction Stop "
        f"| Where-Object {{ $_.TaskName -eq {quoted_name} }})\n"
        "if ($tasks.Count -eq 0) { Write-Output 'null'; exit 0 }\n"
        "if ($tasks.Count -gt 1 -or $tasks[0].TaskPath -ne '\\') {\n"
        "  [Console]::Error.WriteLine('Ambiguous Analytics scheduled task; left unchanged')\n"
        "  exit 4\n"
        "}\n"
        "$t = $tasks[0]\n"
        "$acts = @($t.Actions | ForEach-Object { @{ "
        "execute = [string]$_.Execute; arguments = [string]$_.Arguments; "
        "directory = [string]$_.WorkingDirectory } })\n"
        "$interval = ''\n"
        "$start_boundary = ''\n"
        "if ($t.Triggers.Count -gt 0) {\n"
        "  $start_boundary = [string]$t.Triggers[0].StartBoundary\n"
        "  if ($t.Triggers[0].Repetition) {\n"
        "    $interval = [string]$t.Triggers[0].Repetition.Interval\n"
        "  }\n"
        "}\n"
        "[pscustomobject]@{\n"
        "  task_name = [string]$t.TaskName\n"
        "  task_path = [string]$t.TaskPath\n"
        "  state = [string]$t.State\n"
        "  enabled = [bool]$t.Settings.Enabled\n"
        "  logon_type = [string]$t.Principal.LogonType\n"
        "  execution_time_limit = [string]$t.Settings.ExecutionTimeLimit\n"
        "  repetition_interval = $interval\n"
        "  start_boundary = $start_boundary\n"
        "  actions = $acts\n"
        "} | ConvertTo-Json -Depth 4 -Compress\n"
    )
    res = _run_ps(script, runner=runner)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(f"Failed to query scheduled task '{task_name}': {detail}")
    raw = (res.stdout or "").strip()
    if not raw or raw == "null":
        return None
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else None


def _iso_minutes(minutes: int) -> str:
    if minutes % 60 == 0:
        return f"PT{minutes // 60}H"
    return f"PT{minutes}M"


def _register_analytics_task(
    task_name: str,
    execute: str,
    arguments: str,
    logon_type: str,
    *,
    interval_hours: int,
    execution_time_limit_minutes: int,
    start_minute: int,
    working_dir: Path,
    runner: _Runner = subprocess.run,
) -> subprocess.CompletedProcess[str]:
    q_exec = _ps_quote(execute)
    q_args = _ps_quote(arguments)
    q_logon = _ps_quote(logon_type)
    q_name = _ps_quote(task_name)
    q_wd = _ps_quote(str(working_dir))
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        f"$action = New-ScheduledTaskAction -Execute {q_exec} "
        f"-Argument {q_args} -WorkingDirectory {q_wd}\n"
        f"$trigger = New-ScheduledTaskTrigger -Once "
        f"-At (Get-Date).Date.AddMinutes({start_minute}) "
        f"-RepetitionInterval (New-TimeSpan -Hours {interval_hours})\n"
        "$trigger.Repetition.StopAtDurationEnd = $false\n"
        "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries "
        "-DontStopIfGoingOnBatteries -StartWhenAvailable "
        f"-ExecutionTimeLimit (New-TimeSpan -Minutes {execution_time_limit_minutes}) "
        "-MultipleInstances IgnoreNew\n"
        '$userId = if ($env:USERDOMAIN) { "$env:USERDOMAIN\\$env:USERNAME" } '
        "else { $env:USERNAME }\n"
        "$principal = New-ScheduledTaskPrincipal -UserId $userId "
        f"-LogonType {q_logon} -RunLevel Limited\n"
        f"Register-ScheduledTask -TaskName {q_name} -TaskPath '\\' "
        "-Action $action -Trigger $trigger -Settings $settings -Principal $principal "
        "-Description 'Compile daily Copilot CLI fleet analytics JSON datasets (agent-logger)' "
        "-Force | Out-Null\n"
    )
    return _run_ps(script, runner=runner)


def _unregister_analytics_task(
    task_name: str, *, runner: _Runner = subprocess.run
) -> subprocess.CompletedProcess[str]:
    q_name = _ps_quote(task_name)
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        f"Unregister-ScheduledTask -TaskName {q_name} -TaskPath '\\' "
        "-Confirm:$false -ErrorAction Stop\n"
    )
    return _run_ps(script, runner=runner)


def _parse_start_minute(start_boundary: str) -> int | None:
    """Extract the minute (0..59) from a Task Scheduler ISO-8601 StartBoundary."""
    match = re.search(r"T\d{2}:(\d{2}):", start_boundary)
    if not match:
        return None
    minute = int(match.group(1))
    return minute if 0 <= minute <= 59 else None


def reconcile_analytics_scheduled_task(
    home: Path,
    *,
    pythonw: Path | None = None,
    dry_run: bool = False,
    runner: _Runner = subprocess.run,
) -> str:
    """Reconcile (or dry-run preview) the analytics Windows Scheduled Task."""
    policy = analytics_scheduled_task(home)
    if policy == "preserve":
        return "preserved"

    task_name = analytics_task_name_for_root(home)
    new_default, legacy_default = _default_roots()
    legacy_home = legacy_default if _norm_win_path(home) == _norm_win_path(new_default) else None
    existing = _query_analytics_task(task_name, runner=runner)

    if policy == "absent":
        if existing is None:
            return "already-absent"
        actions = existing.get("actions") or []
        if len(actions) != 1 or not is_owned_analytics_task_action(
            str(actions[0].get("execute", "")),
            str(actions[0].get("arguments", "")),
            home=home,
            legacy_home=legacy_home,
        ):
            raise RuntimeError(
                "Analytics scheduled task action is foreign or unsupported; left unchanged"
            )
        if existing.get("state") == "Disabled" or not existing.get("enabled", True):
            raise RuntimeError(
                "Analytics scheduled task is disabled; retain its independent hold before "
                "task-only retirement"
            )
        if dry_run:
            return "would-remove"
        res = _unregister_analytics_task(task_name, runner=runner)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            if _is_access_denied(detail):
                print(
                    f"WARNING: could not unregister scheduled task '{task_name}' "
                    f"(Access is denied); run from an elevated prompt: "
                    f'schtasks /Delete /TN "{task_name}" /F',
                    file=sys.stderr,
                )
                return "access-denied"
            raise RuntimeError(f"Failed to unregister scheduled task '{task_name}': {detail}")
        return "removed"

    # policy == "enabled"
    cfg = load_config(home=home, include_repo=False)
    sched = cfg.analytics_schedule
    interval_hours = sched["interval_hours"]
    limit_minutes = sched["execution_time_limit_minutes"]
    start_minute = sched["start_minute"]
    desired_interval_iso = f"PT{interval_hours}H"
    desired_limit_iso = _iso_minutes(limit_minutes)

    existing_exec = ""
    existing_args = ""
    existing_logon = ""
    existing_limit = ""
    existing_interval = ""
    existing_start_minute: int | None = None
    is_enabled = False
    if existing is not None:
        actions = existing.get("actions") or []
        if len(actions) != 1 or not is_owned_analytics_task_action(
            str(actions[0].get("execute", "")),
            str(actions[0].get("arguments", "")),
            home=home,
            legacy_home=legacy_home,
        ):
            print(
                f"WARNING: scheduled task '{task_name}' has a foreign action; left unchanged",
                file=sys.stderr,
            )
            return "foreign-preserved"
        existing_exec = str(actions[0].get("execute", ""))
        existing_args = str(actions[0].get("arguments", "")).strip()
        existing_logon = str(existing.get("logon_type", ""))
        existing_limit = str(existing.get("execution_time_limit", "")).strip()
        existing_interval = str(existing.get("repetition_interval", "")).strip()
        existing_start_minute = _parse_start_minute(str(existing.get("start_boundary", "")))
        is_enabled = bool(existing.get("enabled", False)) and existing.get("state") != "Disabled"
        if not is_enabled:
            print(
                f"WARNING: scheduled task '{task_name}' is disabled; preserving independent hold",
                file=sys.stderr,
            )
            return "disabled-preserved"

    logon_type = desired_logon_type()
    execute, arguments = desired_analytics_task_action(home, pythonw=pythonw)
    work_timeout = max(60, (limit_minutes - 5) * 60)

    if not dry_run:
        # Refresh owned launcher even when task registration itself is unchanged,
        # matching application_start.reconcile_windows_scheduled_task.
        write_analytics_task_launcher(home, work_timeout_seconds=work_timeout)

    if (
        existing is not None
        and is_enabled
        and _norm_win_path(Path(existing_exec)) == _norm_win_path(Path(execute))
        and existing_args == arguments.strip()
        and existing_logon.lower() == logon_type.lower()
        and existing_limit.upper() == desired_limit_iso.upper()
        and existing_interval.upper() == desired_interval_iso.upper()
        and existing_start_minute == start_minute
    ):
        return "unchanged"

    if dry_run:
        return "would-update" if existing is not None else "would-register"

    res = _register_analytics_task(
        task_name,
        execute,
        arguments,
        logon_type,
        interval_hours=interval_hours,
        execution_time_limit_minutes=limit_minutes,
        start_minute=start_minute,
        working_dir=home,
        runner=runner,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        if _is_access_denied(detail):
            print(
                f"WARNING: could not register scheduled task '{task_name}' (Access is denied); "
                f'one-time fix from an elevated prompt: schtasks /Delete /TN "{task_name}" /F',
                file=sys.stderr,
            )
            return "access-denied"
        raise RuntimeError(f"Failed to register scheduled task '{task_name}': {detail}")
    return "updated" if existing is not None else "registered"
