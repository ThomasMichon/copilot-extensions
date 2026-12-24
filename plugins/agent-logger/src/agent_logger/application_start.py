"""New-footprint application start callback for ``agent-logger`` Windows scheduling."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from typing import Any

from agent_procutil import no_window_kwargs

from agent_logger.config import home_dir
from agent_logger.scheduling import windows_scheduled_task

_TASK_BASE_NAME = "Agent Logger Session Sync"
_WINDOWS_TASK_POLICY_LIMIT = 16384
_MIGRATION_LEDGER_LIMIT = 1024 * 1024
_LAUNCHER_SCAN_LIMIT = 256 * 1024
_MIGRATION_LEDGER_SCHEMA = "copilot-extensions.footprint-migration-registrations"
_VERSION_TOKEN_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,255}$")
_ACCESS_DENIED_MARKERS = ("access is denied", "0x80070005", "unauthorizedaccessexception")
_PRESERVED_ENV_KEYS = ("AGENT_LOGGER_REPO_CONFIG", "AGENT_WORKTREES_REPOS_YAML")
_LEGACY_REPO_ENV_LINE_RE = re.compile(
    r"^\$env:(AGENT_LOGGER_REPO_CONFIG|AGENT_WORKTREES_REPOS_YAML)\s*=\s*'((?:[^']|'')*)'$"
)
_LAUNCHER_PRESERVED_ENV_RE = re.compile(
    r"^_PRESERVED_ENV(?:\s*:\s*dict\[str,\s*str\])?\s*=\s*(\{.*\})$"
)

_LAUNCHER_TEMPLATE = (
    '"""Version-agnostic headless Windows Scheduled Task runner for agent-logger."""\n'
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
_WORK_TIMEOUT_SECONDS: float = 25 * 60
_CLEANUP_RESERVE_SECONDS: float = 15.0
_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,255}$")
_PRESERVED_ENV: dict[str, str] = __PRESERVED_ENV_JSON__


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


def _terminate_tree(proc: subprocess.Popen[bytes], job: JobHandle | None) -> None:
    if job is not None:
        try:
            job.terminate_and_wait(_CLEANUP_RESERVE_SECONDS)
        finally:
            job.close()
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        return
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
        return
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
        except subprocess.TimeoutExpired:
            pass


def main() -> int:
    home = Path(__file__).resolve().parent.parent
    logs_dir = home / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / "session-sync.log"
    _rotate_log(log_path)
    with log_path.open("a", encoding="utf-8") as stream:
        stream.write(f"[{_now_utc()}] start\\n")
        stream.flush()
        job: JobHandle | None = None
        try:
            python_exe = _resolve_python(home)
            env = {
                k: v for k, v in os.environ.items()
                if k.upper() not in {"PYTHONPATH", "PYTHONHOME"}
            }
            env["PYTHONUTF8"] = "1"
            env["AGENT_LOGGER_HOME"] = str(home)
            for key, value in _PRESERVED_ENV.items():
                if value:
                    env[key] = value
            extra: dict[str, object] = {}
            if os.name != "nt":
                extra["start_new_session"] = True
            proc, job = spawn_sync_in_kill_on_close_job(
                [str(python_exe), "-I", "-B", "-u", "-X", "utf8", "-m",
                 "agent_logger.sync.engine", "run", "--prune"],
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
                _terminate_tree(proc, job)
                job = None
                stream.write(f"[{_now_utc()}] exit=124 (timed out)\\n")
                stream.flush()
                return 124
            stream.write(f"[{_now_utc()}] exit={returncode}\\n")
            stream.flush()
            return returncode
        except Exception as exc:
            stream.write(f"[{_now_utc()}] error={exc}\\n")
            stream.flush()
            return 1
        finally:
            if job is not None:
                job.close()


if __name__ == "__main__":
    raise SystemExit(main())
'''
)


def _norm_win_path(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _user_profile() -> Path:
    raw = os.environ.get("USERPROFILE") or os.environ.get("HOME")
    return Path(raw) if raw else Path.home()


def _default_roots() -> tuple[Path, Path]:
    profile = _user_profile()
    return (
        profile / ".copilot-extensions" / "apps" / "agent-logger",
        profile / ".agent-logger",
    )


def task_name_for_root(home: Path) -> str:
    """Return the Windows Scheduled Task name for ``home``."""
    norm = _norm_win_path(home)
    for default in _default_roots():
        if norm == _norm_win_path(default):
            return _TASK_BASE_NAME
    digest = hashlib.sha256(str(home).lower().encode("utf-8")).hexdigest()[:12]
    return f"{_TASK_BASE_NAME} - {digest}"


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _is_ordinary_bounded_file(path: Path, limit: int) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return (
        not stat.S_ISLNK(info.st_mode)
        and stat.S_ISREG(info.st_mode)
        and not (getattr(info, "st_file_attributes", 0) & 0x400)
        and info.st_size <= limit
    )


def extract_preserved_env_from_ps1(path: Path) -> dict[str, str]:
    """Extract ``AGENT_LOGGER_REPO_CONFIG`` / ``AGENT_WORKTREES_REPOS_YAML`` from a legacy ps1."""
    if not _is_ordinary_bounded_file(path, _LAUNCHER_SCAN_LIMIT):
        return {}
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return {}
    found: dict[str, str] = {}
    for raw_line in text.splitlines():
        match = _LEGACY_REPO_ENV_LINE_RE.fullmatch(raw_line.strip())
        if match and match.group(1) not in found:
            value = match.group(2).replace("''", "'")
            if value:
                found[match.group(1)] = value
    return {k: found[k] for k in _PRESERVED_ENV_KEYS if k in found}


def extract_preserved_env_from_launcher(path: Path) -> dict[str, str]:
    """Extract previously preserved selector env entries from ``session-sync-task.py``."""
    if not _is_ordinary_bounded_file(path, _LAUNCHER_SCAN_LIMIT):
        return {}
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return {}
    for raw_line in text.splitlines():
        match = _LAUNCHER_PRESERVED_ENV_RE.fullmatch(raw_line.strip())
        if match:
            try:
                parsed = json.loads(match.group(1))
            except ValueError:
                return {}
            if not isinstance(parsed, dict):
                return {}
            return {
                k: v for k in _PRESERVED_ENV_KEYS
                if isinstance((v := parsed.get(k)), str) and v
            }
    return {}


def write_sync_task_launcher(
    home: Path, *, preserved_env: dict[str, str] | None = None,
) -> Path:
    """Atomically write ``<home>/bin/session-sync-task.py`` and ensure ``logs/`` exists."""
    launcher = home / "bin" / "session-sync-task.py"
    (home / "logs").mkdir(parents=True, exist_ok=True)
    sanitized = {
        k: v for k in _PRESERVED_ENV_KEYS
        if preserved_env and isinstance((v := preserved_env.get(k)), str) and v
    }
    content = _LAUNCHER_TEMPLATE.replace(
        "__PRESERVED_ENV_JSON__", json.dumps(sanitized, sort_keys=True),
    )
    _atomic_write_text(launcher, content)
    return launcher


def resolve_slot_pythonw(home: Path) -> Path:
    """Resolve ``pythonw.exe`` for the currently selected slot (headless GUI subsystem)."""
    marker = home / "current-version"
    if marker.is_file():
        version = marker.read_text(encoding="utf-8-sig").strip()
        if version and _VERSION_TOKEN_RE.fullmatch(version) and ".." not in version:
            slot = home / "versions" / version
            for candidate in (
                slot / ".venv" / "Scripts" / "pythonw.exe",
                slot / "Scripts" / "pythonw.exe",
                slot / ".venv" / "Scripts" / "python.exe",
                slot / "Scripts" / "python.exe",
            ):
                if candidate.is_file():
                    return candidate
    current = Path(sys.executable)
    sibling_gui = current.with_name("pythonw.exe")
    if sibling_gui.is_file():
        return sibling_gui
    return current


def desired_task_action(home: Path, *, pythonw: Path | None = None) -> tuple[str, str]:
    """Return ``(execute, arguments)`` for the new-footprint Windows Scheduled Task."""
    launcher = home / "bin" / "session-sync-task.py"
    exe = pythonw if pythonw is not None else resolve_slot_pythonw(home)
    return str(exe), f'-I -B -X utf8 "{launcher}"'


def _win_basename(path_text: str) -> str:
    return PureWindowsPath(path_text).name.lower() if path_text else ""


def _matches_legacy_ps1_action(execute: str, arguments: str, root: Path) -> bool:
    exe_name = _win_basename(execute)
    args_norm = arguments.strip()
    launcher_py = root / "bin" / "session-sync-task.py"
    launcher_ps1 = root / "bin" / "session-sync-task.ps1"
    if exe_name in {"pythonw.exe", "python.exe"}:
        if re.fullmatch(
            r'-I\s+"' + re.escape(str(launcher_py))
            + r'"\s+"[^"]+[\\/](?:pwsh|powershell)\.exe"\s+"'
            + re.escape(str(launcher_ps1)) + r'"',
            args_norm,
            re.IGNORECASE,
        ):
            return True
    native = root / "bin" / "bootstrap-capture.exe"
    log = root / "logs" / "session-sync.log"
    if _norm_win_path(Path(execute)) == _norm_win_path(native):
        if re.fullmatch(
            r'--task\s+\d+\s+\d+\s+"' + re.escape(str(log)) + r'"\s+"'
            + re.escape(str(root)) + r'"\s+"[^"]+[\\/](?:pwsh|powershell)\.exe"'
            + r'\s+-NoProfile\s+-NonInteractive\s+-ExecutionPolicy\s+Bypass\s+-File\s+"'
            + re.escape(str(launcher_ps1)) + r'"',
            args_norm,
            re.IGNORECASE,
        ):
            return True
    return False


def _matches_root_action(execute: str, arguments: str, root: Path) -> bool:
    exe_name = _win_basename(execute)
    args_norm = arguments.strip()
    launcher_py = root / "bin" / "session-sync-task.py"
    # New-footprint Python launcher:
    # pythonw.exe (or python.exe) -I -B -X utf8 "<root>\bin\session-sync-task.py"
    if exe_name in {"pythonw.exe", "python.exe"}:
        if re.fullmatch(
            r'-I(?:\s+-B)?(?:\s+-X\s+utf8)?\s+"' + re.escape(str(launcher_py)) + r'"',
            args_norm,
            re.IGNORECASE,
        ):
            return True
    return _matches_legacy_ps1_action(execute, arguments, root)


def _legacy_ps1_for_action(
    execute: str, arguments: str, *, home: Path, legacy_home: Path | None,
) -> Path | None:
    candidates = [legacy_home, home] if legacy_home is not None else [home]
    for root in candidates:
        if _matches_legacy_ps1_action(execute, arguments, root):
            return root / "bin" / "session-sync-task.ps1"
    return None


def _task_command(actions: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for action in actions:
        line = f"{action.get('execute') or ''} {action.get('arguments') or ''}".strip()
        directory = action.get("directory") or ""
        if directory:
            line += f" [in {directory}]"
        lines.append(line)
    return "\n".join(lines)


def is_migration_held_task(
    existing: dict[str, Any], *, legacy_home: Path | None,
) -> bool:
    """Return True only when ``existing`` is a legacy task held by footprint migration."""
    if legacy_home is None:
        return False
    actions = existing.get("actions") or []
    if len(actions) != 1:
        return False
    if not _matches_root_action(
        str(actions[0].get("execute", "")),
        str(actions[0].get("arguments", "")),
        legacy_home,
    ):
        return False
    ledger = _user_profile() / ".copilot-extensions" / "footprint-migration" / "registrations.json"
    if not _is_ordinary_bounded_file(ledger, _MIGRATION_LEDGER_LIMIT):
        return False
    try:
        doc = json.loads(ledger.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    if not isinstance(doc, dict) or doc.get("schema") != _MIGRATION_LEDGER_SCHEMA:
        return False
    held = doc.get("held")
    if not isinstance(held, dict):
        return False
    task_path = str(existing.get("task_path") or "\\")
    task_name = str(existing.get("task_name") or "")
    full_name = f"{task_path}{task_name}"
    entry = held.get(f"scheduled-task:{full_name}")
    if not isinstance(entry, dict):
        return False
    apps = entry.get("apps")
    return (
        entry.get("kind") == "scheduled-task"
        and entry.get("name") == full_name
        and entry.get("side") == "legacy"
        and entry.get("restoreOn") == "legacy"
        and isinstance(apps, list)
        and "agent-logger" in apps
        and entry.get("command") == _task_command(actions)
    )


def is_owned_task_action(
    execute: str, arguments: str, *, home: Path, legacy_home: Path | None = None,
) -> bool:
    """Return True if ``(execute, arguments)`` belongs to this or a migrated legacy install."""
    if not execute:
        return False
    if _matches_root_action(execute, arguments, home):
        return True
    if legacy_home is not None and _norm_win_path(legacy_home) != _norm_win_path(home):
        if _matches_root_action(execute, arguments, legacy_home):
            return True
    return False


def desired_logon_type() -> str:
    """Honor optional ``~/.copilot-extensions/windows-task-policy.json`` (default Interactive)."""
    raw = os.environ.get("COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY", "").strip()
    policy_path = (
        Path(raw)
        if raw
        else (_user_profile() / ".copilot-extensions" / "windows-task-policy.json")
    )
    if not policy_path.exists() and not policy_path.is_symlink():
        return "Interactive"
    info = policy_path.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & 0x400
        or info.st_size > _WINDOWS_TASK_POLICY_LIMIT
    ):
        raise ValueError("Windows task policy must be a bounded ordinary file")
    doc = json.loads(policy_path.read_text(encoding="utf-8-sig"))
    if (
        not isinstance(doc, dict)
        or doc.get("schema") != "copilot-extensions.windows-task-policy"
        or doc.get("version") != 1
        or doc.get("logon_type") not in {"interactive", "s4u"}
    ):
        raise ValueError(
            "Windows task policy must declare schema v1 and logon_type interactive or s4u"
        )
    return "S4U" if doc["logon_type"] == "s4u" else "Interactive"


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _powershell_executable() -> str:
    found = shutil.which("pwsh.exe") or shutil.which("pwsh")
    if found:
        return found
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    return str(Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")


def _is_access_denied(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _ACCESS_DENIED_MARKERS)


_Runner = Callable[..., subprocess.CompletedProcess[str]]


_PS_UTF8_PREFIX = "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"


def _run_ps(script: str, *, runner: _Runner = subprocess.run) -> subprocess.CompletedProcess[str]:
    return runner(
        [
            _powershell_executable(),
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            _PS_UTF8_PREFIX + script,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        stdin=subprocess.DEVNULL,
        **no_window_kwargs(),
    )


def _query_task(task_name: str, *, runner: _Runner = subprocess.run) -> dict[str, Any] | None:
    quoted_name = _ps_quote(task_name)
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$tasks = @(Get-ScheduledTask -ErrorAction Stop "
        f"| Where-Object {{ $_.TaskName -eq {quoted_name} }})\n"
        "if ($tasks.Count -eq 0) { Write-Output 'null'; exit 0 }\n"
        "if ($tasks.Count -gt 1 -or $tasks[0].TaskPath -ne '\\') {\n"
        "  [Console]::Error.WriteLine('Ambiguous Logger scheduled task; left unchanged')\n"
        "  exit 4\n"
        "}\n"
        "$t = $tasks[0]\n"
        "$acts = @($t.Actions | ForEach-Object { @{ "
        "execute = [string]$_.Execute; arguments = [string]$_.Arguments; "
        "directory = [string]$_.WorkingDirectory } })\n"
        "[pscustomobject]@{\n"
        "  task_name = [string]$t.TaskName\n"
        "  task_path = [string]$t.TaskPath\n"
        "  state = [string]$t.State\n"
        "  enabled = [bool]$t.Settings.Enabled\n"
        "  logon_type = [string]$t.Principal.LogonType\n"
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


def _register_task(
    task_name: str, execute: str, arguments: str, logon_type: str,
    *, runner: _Runner = subprocess.run,
) -> subprocess.CompletedProcess[str]:
    q_exec = _ps_quote(execute)
    q_args = _ps_quote(arguments)
    q_logon = _ps_quote(logon_type)
    q_name = _ps_quote(task_name)
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        f"$action = New-ScheduledTaskAction -Execute {q_exec} -Argument {q_args}\n"
        "$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddMinutes(5) "
        "-RepetitionInterval (New-TimeSpan -Hours 4)\n"
        "$trigger.Repetition.StopAtDurationEnd = $false\n"
        "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries "
        "-DontStopIfGoingOnBatteries -StartWhenAvailable "
        "-ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew\n"
        '$userId = if ($env:USERDOMAIN) { "$env:USERDOMAIN\\$env:USERNAME" } '
        "else { $env:USERNAME }\n"
        "$principal = New-ScheduledTaskPrincipal -UserId $userId "
        f"-LogonType {q_logon} -RunLevel Limited\n"
        f"Register-ScheduledTask -TaskName {q_name} -TaskPath '\\' "
        "-Action $action -Trigger $trigger -Settings $settings -Principal $principal "
        "-Description 'Sync Copilot CLI sessions to central store (agent-logger)' "
        "-Force | Out-Null\n"
    )
    return _run_ps(script, runner=runner)


def _unregister_task(
    task_name: str, *, runner: _Runner = subprocess.run,
) -> subprocess.CompletedProcess[str]:
    q_name = _ps_quote(task_name)
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        f"Unregister-ScheduledTask -TaskName {q_name} -TaskPath '\\' "
        "-Confirm:$false -ErrorAction Stop\n"
    )
    return _run_ps(script, runner=runner)


def reconcile_windows_scheduled_task(
    home: Path,
    *,
    pythonw: Path | None = None,
    runner: _Runner = subprocess.run,
) -> str:
    """Reconcile the Windows Scheduled Task for ``home`` per installation-local ``config.yaml``."""
    policy = windows_scheduled_task(home)
    if policy == "preserve":
        return "preserved"

    task_name = task_name_for_root(home)
    new_default, legacy_default = _default_roots()
    legacy_home = legacy_default if _norm_win_path(home) == _norm_win_path(new_default) else None
    existing = _query_task(task_name, runner=runner)

    if policy == "absent":
        if existing is None:
            return "already-absent"
        actions = existing.get("actions") or []
        if len(actions) != 1 or not is_owned_task_action(
            str(actions[0].get("execute", "")),
            str(actions[0].get("arguments", "")),
            home=home,
            legacy_home=legacy_home,
        ):
            raise RuntimeError(
                "Logger scheduled task action is foreign or unsupported; left unchanged"
            )
        if existing.get("state") == "Disabled" or not existing.get("enabled", True):
            raise RuntimeError(
                "Logger scheduled task is disabled; retain its independent hold before "
                "task-only retirement"
            )
        res = _unregister_task(task_name, runner=runner)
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
    existing_exec = ""
    existing_args = ""
    existing_logon = ""
    is_enabled = False
    if existing is not None:
        actions = existing.get("actions") or []
        if len(actions) != 1 or not is_owned_task_action(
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
        is_enabled = bool(existing.get("enabled", False)) and existing.get("state") != "Disabled"
        if not is_enabled and not is_migration_held_task(existing, legacy_home=legacy_home):
            print(
                f"WARNING: scheduled task '{task_name}' is disabled; preserving independent hold",
                file=sys.stderr,
            )
            return "disabled-preserved"

    logon_type = desired_logon_type()
    preserved_env = extract_preserved_env_from_launcher(home / "bin" / "session-sync-task.py")
    if existing is not None:
        legacy_ps1 = _legacy_ps1_for_action(
            existing_exec, existing_args, home=home, legacy_home=legacy_home,
        )
        if legacy_ps1 is not None:
            preserved_env.update(extract_preserved_env_from_ps1(legacy_ps1))
    write_sync_task_launcher(home, preserved_env=preserved_env)
    execute, arguments = desired_task_action(home, pythonw=pythonw)

    if (
        existing is not None
        and is_enabled
        and _norm_win_path(Path(existing_exec)) == _norm_win_path(Path(execute))
        and existing_args == arguments.strip()
        and existing_logon.lower() == logon_type.lower()
    ):
        return "unchanged"

    res = _register_task(task_name, execute, arguments, logon_type, runner=runner)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        if _is_access_denied(detail):
            print(
                f"WARNING: could not register scheduled task '{task_name}' (Access is denied); "
                f"one-time fix from an elevated prompt: schtasks /Delete /TN \"{task_name}\" /F",
                file=sys.stderr,
            )
            return "access-denied"
        raise RuntimeError(f"Failed to register scheduled task '{task_name}': {detail}")
    return "updated" if existing is not None else "registered"


def cmd_source_start(_args: argparse.Namespace) -> int:
    """New-footprint application start callback: reconcile Windows scheduling if configured."""
    if sys.platform != "win32":
        return 0
    raw_home = os.environ.get("AGENT_LOGGER_HOME")
    home = Path(raw_home) if raw_home else home_dir()
    reconcile_windows_scheduled_task(home)
    from agent_logger.analytics_schedule import reconcile_analytics_scheduled_task

    reconcile_analytics_scheduled_task(home)
    return 0
