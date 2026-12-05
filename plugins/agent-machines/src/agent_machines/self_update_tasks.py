"""Unattended-scheduling management for agent-machines self-update.

Windows uses Scheduled Tasks (``schtasks``/``Register-ScheduledTask`` via
PowerShell). Linux/WSL uses per-user ``systemd`` timers (``systemctl
--user``) -- a common pattern for unattended per-user timers, reachable
without an active login session once ``loginctl enable-linger`` has been
set for the account. Both platforms share the same reconcile/status result
shapes so callers (the CLI, the ``self-update`` resource, and ``restore``'s
drift reconciliation) never branch on platform themselves.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from sys import modules as _modules
from typing import Any, Callable

from .scheduler_retirement import (
    CommandOutcome, SchedulerRunner, TaskConfigWriter,
    RetirementBusy,
    definition_machine,
    require_linux_retirement,
    require_windows_retirement,
    windows_definition_owned,
    windows_mutation_guard_script,
    windows_retirement_script,
    windows_task_snapshot,
)
from .self_update_state import TIER_SPECS, tier_status
from .windows_scheduler_registration import windows_registration_script


@dataclass
class ScheduledTaskSnapshot:
    task_name: str
    present: bool
    enabled: bool | None = None
    state: str | None = None
    logon_type: str | None = None
    description: str | None = None
    execute: str | None = None
    arguments: str | None = None
    working_directory: str | None = None
    trigger_kind: str | None = None
    trigger_value: int | None = None
    matching: bool = False
    unavailable: bool = False
    task_path: str | None = None
    action_count: int | None = None
    trigger_count: int | None = None
    run_level: str | None = None


@dataclass
class ScheduledTaskReconcileResult:
    tier: str
    desired_state: str
    status: str
    changed: bool
    detail: str
    snapshot: ScheduledTaskSnapshot | None = None
    commands: list[list[str]] = field(default_factory=list)
    attempted_elevation: bool = False

    @property
    def ok(self) -> bool:
        return self.status not in {"error", "deferred"}

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "desired_state": self.desired_state,
            "status": self.status,
            "changed": self.changed,
            "ok": self.ok,
            "detail": self.detail,
            "snapshot": self.snapshot.__dict__ if self.snapshot is not None else None,
            "commands": self.commands,
            "attempted_elevation": self.attempted_elevation,
        }


@dataclass
class ScheduledTaskStatus:
    tier: str
    opted_in: bool
    task_name: str
    registered: bool
    enabled: bool | None = None
    matching: bool = False
    state: str | None = None
    detail: str = ""
    last_attempt: str | None = None
    last_success: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def runtime_root(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home()
    return base / ".agent-machines"  # marketplace-isolation: allow legacy-compatibility


def task_binstub_path(home: Path | None = None) -> str:
    if sys.platform == "win32":
        raw_home = home if home is not None else Path.home()
        base = PureWindowsPath(str(raw_home))
    else:
        base = home if home is not None else Path.home()
    command = "agent-machines.cmd" if sys.platform == "win32" else "agent-machines"
    return str(base / ".local" / "bin" / command)


def _task_command_parts(
    tier: str, *, machine: str | None = None, home: Path | None = None
) -> list[str]:
    parts = [task_binstub_path(home), "self-update", "run", "--tier", tier]
    if machine:
        parts.extend(["--machine", machine])
    return parts


def task_description(tier: str) -> str:
    if tier == "watchdog":
        return "agent-machines unattended self-update watchdog (hourly dtssh liveness)"
    if tier == "sweep":
        return "agent-machines unattended self-update sweep (daily reconcile)"
    raise ValueError(f"unknown self-update tier: {tier}")


def task_action_arguments(
    tier: str, *, machine: str | None = None, home: Path | None = None
) -> str:
    if sys.platform == "win32":
        command = subprocess.list2cmdline(
            _task_command_parts(tier, machine=machine, home=home)
        )
        return f"--headless cmd.exe /c {command}"
    command = " ".join(
        _systemd_quote(part) for part in _task_command_parts(tier, machine=machine, home=home)
    )
    return f"--headless {command}"


def task_working_directory(home: Path | None = None) -> str:
    return str(runtime_root(home))


def install_retry_command(tier: str, *, machine: str | None = None) -> list[str]:
    command = ["agent-machines", "self-update", "install", "--tier", tier]
    if machine:
        command.extend(["--machine", machine])
    return command


def _normalize_windows_text(value: str | None) -> str:
    return (value or "").replace("/", "\\").casefold().strip()


def _ps_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _powershell_binary(resolve_binary: Callable[[str], str | None]) -> str:
    binary = resolve_binary("pwsh") or resolve_binary("powershell")
    if binary is None:
        raise RuntimeError("pwsh or powershell is required to manage Scheduled Tasks")
    return binary


def _run_powershell(
    script: str, *, runner: SchedulerRunner,
    resolve_binary: Callable[[str], str | None], timeout: int = 300,
) -> CommandOutcome:
    return runner(
        [
            _powershell_binary(resolve_binary),
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            script,
        ],
        timeout=timeout,
    )


def task_definition_matches(
    snapshot: ScheduledTaskSnapshot,
    tier: str,
    *,
    machine: str | None = None,
    home: Path | None = None,
) -> bool:
    return (
        snapshot.present
        and (snapshot.arguments or "").casefold()
        == task_action_arguments(tier, home=home, machine=machine).casefold()
        and windows_definition_owned(
            "self", _modules[__name__], snapshot, tier, home=home, machine=machine,
        )
    )


def _snapshot_from_payload(
    tier: str,
    payload: dict[str, Any],
    *,
    machine: str | None = None,
    home: Path | None = None,
) -> ScheduledTaskSnapshot:
    snapshot = windows_task_snapshot(ScheduledTaskSnapshot, TIER_SPECS[tier].task_name, payload)
    snapshot.matching = task_definition_matches(snapshot, tier, machine=machine, home=home)
    return snapshot


def query_scheduled_task(
    tier: str,
    *,
    machine: str | None = None,
    runner: SchedulerRunner,
    resolve_binary: Callable[[str], str | None],
    home: Path | None = None,
) -> ScheduledTaskSnapshot:
    task_name = TIER_SPECS[tier].task_name
    daily_trigger_type = (
        "Microsoft.Management.Infrastructure.CimInstance#MSFT_TaskDailyTrigger"
    )
    script = f"""
if (-not (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue)) {{
  throw 'ScheduledTasks cmdlets are unavailable'
}}
try {{
  $matches = @(Get-ScheduledTask -TaskName {_ps_literal(task_name)} -ErrorAction Stop)
}} catch {{
  if ($_.CategoryInfo.Category -ne [System.Management.Automation.ErrorCategory]::ObjectNotFound -or
      $_.FullyQualifiedErrorId -ne 'CmdletizationQuery_NotFound_TaskName,Get-ScheduledTask') {{
    throw
  }}
  $matches = @()
}}
if ($matches.Count -gt 1) {{ throw 'multiple same-name tasks; ownership is ambiguous' }}
if ($matches.Count -eq 0) {{
  [ordered]@{{ present = $false }} | ConvertTo-Json -Compress
  exit 0
}}
$task = $matches[0]
$actions = @($task.Actions | Where-Object {{ $null -ne $_ }})
$triggers = @($task.Triggers | Where-Object {{ $null -ne $_ }})
if ($actions.Count -ne 1 -or $triggers.Count -ne 1) {{
  [ordered]@{{
    present = $true
    task_path = [string]$task.TaskPath
    state = [string]$task.State
    action_count = $actions.Count
    trigger_count = $triggers.Count
  }} | ConvertTo-Json -Compress
  exit 0
}}
$action = $actions[0]
$trigger = $triggers[0]
$enabled = $null
try {{
  $enabled = [bool]$task.Settings.Enabled
}} catch {{
  $enabled = [string]$task.State -ne 'Disabled'
}}
$triggerKind = $null
$triggerValue = $null
if ($trigger.PSObject.TypeNames -contains {_ps_literal(daily_trigger_type)}) {{
  $triggerKind = 'daily'
  $triggerValue = [int]$trigger.DaysInterval
}} elseif ($trigger.Repetition.Interval) {{
  $triggerKind = 'hourly'
  $triggerValue = 1
}}
[ordered]@{{
  present = $true
  task_path = [string]$task.TaskPath
  action_count = $actions.Count
  trigger_count = $triggers.Count
  run_level = [string]$task.Principal.RunLevel
  enabled = $enabled
  state = [string]$task.State
  logon_type = [string]$task.Principal.LogonType
  description = [string]$task.Description
  execute = [string]$action.Execute
  arguments = [string]$action.Arguments
  working_directory = [string]$action.WorkingDirectory
  trigger_kind = $triggerKind
  trigger_value = $triggerValue
}} | ConvertTo-Json -Compress
""".strip()
    result = _run_powershell(script, runner=runner, resolve_binary=resolve_binary, timeout=300)
    if result.returncode != 0:
        raise RuntimeError(result.output or f"failed to query Scheduled Task {task_name!r}")
    try:
        payload = json.loads(result.stdout.strip() or "{}")
    except ValueError as exc:
        raise RuntimeError(f"invalid Scheduled Task query response for {task_name!r}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"invalid Scheduled Task query response for {task_name!r}")
    return _snapshot_from_payload(tier, payload, machine=machine, home=home)


def register_scheduled_task(
    tier: str,
    *,
    machine: str | None = None,
    runner: SchedulerRunner,
    resolve_binary: Callable[[str], str | None],
    home: Path | None = None,
) -> CommandOutcome:
    tasks = _modules[__name__]
    snapshot = query_scheduled_task(
        tier, runner=runner, resolve_binary=resolve_binary,
        home=home, machine=machine,
    )
    require_windows_retirement("self", tasks, snapshot, tier, home=home)
    script = windows_registration_script(
        "self", tasks, tier, home=home, machine=machine,
        existing_machine=definition_machine(snapshot.arguments or ""),
    )
    return _run_powershell(script, runner=runner, resolve_binary=resolve_binary, timeout=300)


def enable_scheduled_task(
    tier: str, *, runner: SchedulerRunner, resolve_binary: Callable[[str], str | None],
    home: Path | None = None, machine: str | None = None,
) -> CommandOutcome:
    snapshot = query_scheduled_task(
        tier, runner=runner, resolve_binary=resolve_binary, home=home, machine=machine,
    )
    require_windows_retirement(
        "self", _modules[__name__], snapshot, tier, home=home, machine=machine,
    )
    task_name = TIER_SPECS[tier].task_name
    guard = windows_mutation_guard_script(
        "self", _modules[__name__], tier, home=home, machine=machine,
    )
    script = guard + "\n" + f"""
if (-not (Get-Command Enable-ScheduledTask -ErrorAction SilentlyContinue)) {{
  throw 'ScheduledTasks cmdlets are unavailable'
}}
Enable-ScheduledTask -TaskName {_ps_literal(task_name)} -ErrorAction Stop | Out-Null
""".strip()
    return _run_powershell(script, runner=runner, resolve_binary=resolve_binary, timeout=180)


def unregister_scheduled_task(
    tier: str, *, runner: SchedulerRunner, resolve_binary: Callable[[str], str | None],
    home: Path | None = None, machine: str | None = None,
) -> CommandOutcome:
    tasks = _modules[__name__]
    snapshot = query_scheduled_task(
        tier, runner=runner, resolve_binary=resolve_binary, home=home, machine=machine,
    )
    require_windows_retirement("self", tasks, snapshot, tier, home=home, machine=machine)
    script = windows_retirement_script(
        "self", tasks, tier, home=home,
        machine=machine or definition_machine(snapshot.arguments or ""),
    )
    return _run_powershell(script, runner=runner, resolve_binary=resolve_binary, timeout=180)


def _looks_like_access_denied(text: str) -> bool:
    folded = text.casefold()
    return "access is denied" in folded or "0x80070005" in folded


def scheduled_task_retry_message(tier: str, *, existing: bool, machine: str | None = None) -> str:
    action = "update the existing Scheduled Task" if existing else "install the Scheduled Task"
    command = " ".join(install_retry_command(tier, machine=machine))
    return (
        f"Scheduled Task registration needs elevation -- run once from an elevated "
        f"PowerShell to {action}: {command}"
    )


# --- Linux/WSL: per-user systemd timers ------------------------------------
#
# Mirrors the Windows Scheduled Task lifecycle above (query / register /
# unregister / reconcile / status) using ``systemctl --user`` and a pair of
# unit files (a oneshot ``.service`` plus its driving ``.timer``), the same
# pattern already used elsewhere in this facility for unattended per-user
# timers. Reachable without an active login session once ``loginctl
# enable-linger <user>`` is set (`systemd`'s own mechanism for "run this
# user's units even when they're logged out" -- not managed by this module).


def _linux_unit_dir(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home()
    return base / ".config" / "systemd" / "user"


def _linux_service_name(tier: str) -> str:
    return f"{TIER_SPECS[tier].task_name}.service"


def _linux_timer_name(tier: str) -> str:
    return f"{TIER_SPECS[tier].task_name}.timer"


def _linux_service_unit_path(tier: str, home: Path | None = None) -> Path:
    return _linux_unit_dir(home) / _linux_service_name(tier)


def _linux_timer_unit_path(tier: str, home: Path | None = None) -> Path:
    return _linux_unit_dir(home) / _linux_timer_name(tier)


def _systemd_quote(value: str) -> str:
    """Quote one command-line token per systemd's unit-file syntax.

    ``systemd`` splits ``ExecStart=`` similarly to a shell, honoring both
    ``'``/``"`` quoting and backslash escapes -- so an unquoted token
    containing whitespace (a real risk for ``sys.executable``, which is
    environment-dependent and can legitimately live under a path with
    spaces) silently splits into multiple arguments and the unit fails to
    start. Wrap in double quotes and escape embedded backslashes/quotes
    whenever the token needs it; leave plain tokens unquoted for
    readability.
    """
    if value and not any(ch.isspace() or ch in ('"', "'", "\\") for ch in value):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _linux_exec_start(
    tier: str, *, machine: str | None = None, home: Path | None = None
) -> str:
    parts = _task_command_parts(tier, machine=machine, home=home)
    return " ".join(_systemd_quote(part) for part in parts)


def render_linux_service_unit(
    tier: str, *, machine: str | None = None, home: Path | None = None
) -> str:
    base = home if home is not None else Path.home()
    local_bin = base / ".local" / "bin"
    path_value = f"PATH={local_bin}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    return (
        "[Unit]\n"
        f"Description={task_description(tier)}\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={task_working_directory(home)}\n"
        # systemd --user's own manager environment carries a minimal PATH
        # (confirmed live: /usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin
        # :/sbin:/bin, no `~/.local/bin`) -- every facility binstub this
        # sweep shells out to by bare name (agent-worktrees, agent-ssh, ...)
        # lives only in `~/.local/bin`, so an unattended run failed with
        # FileNotFoundError for days before a human noticed the timer never
        # actually converging anything. Prepending it here fixes every
        # subprocess call this service makes, not one call site at a time.
        # Quoted as one token (like ExecStart='s parts) so a home directory
        # containing whitespace doesn't split PATH= into invalid tokens.
        f"Environment={_systemd_quote(path_value)}\n"
        f"ExecStart={_linux_exec_start(tier, machine=machine, home=home)}\n"
    )



def render_linux_timer_unit(tier: str) -> str:
    spec = TIER_SPECS[tier]
    schedule = (
        "OnBootSec=5min\nOnUnitActiveSec=1h\n"
        if spec.schedule_kind == "hourly"
        else "OnCalendar=*-*-* 03:00:00\n"
    )
    return (
        "[Unit]\n"
        f"Description={task_description(tier)}\n"
        "\n"
        "[Timer]\n"
        f"{schedule}"
        "Persistent=true\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def linux_systemd_user_available(
    *, resolve_binary: Callable[[str], str | None], runner: SchedulerRunner,
) -> bool:
    """Best-effort probe: is a reachable ``systemctl --user`` manager here?

    Distinguishes "systemd isn't the init system / no user manager" (skip
    quietly, matching the existing Windows-absent behavior on non-Windows
    platforms without one) from a real failure worth surfacing.
    """
    if resolve_binary("systemctl") is None:
        return False
    try:
        result = runner(["systemctl", "--user", "is-system-running"], timeout=15)
    except Exception:
        return False
    # Only a known-reachable manager state means the unit-management calls
    # below will actually work: "running" is normal, "degraded" still means
    # the manager itself is up (some unrelated unit merely failed). Anything
    # else -- including "offline" (manager present but not started for this
    # session) or unrecognized output -- is not usable and must not be
    # treated as available, or the subsequent is-enabled/registration calls
    # fail with an error instead of the documented "skipped" result.
    state = result.stdout.strip()
    return state in {"running", "degraded"}


def query_systemd_timer(
    tier: str,
    *,
    machine: str | None = None,
    runner: SchedulerRunner,
    resolve_binary: Callable[[str], str | None],
    home: Path | None = None,
) -> ScheduledTaskSnapshot:
    task_name = _linux_timer_name(tier)
    service_path = _linux_service_unit_path(tier, home)
    timer_path = _linux_timer_unit_path(tier, home)
    if not (service_path.exists() and timer_path.exists()):
        return ScheduledTaskSnapshot(task_name=task_name, present=False)
    enabled_result = runner(["systemctl", "--user", "is-enabled", task_name], timeout=30)
    active_result = runner(["systemctl", "--user", "is-active", task_name], timeout=30)
    enabled = enabled_result.stdout.strip() == "enabled"
    state = active_result.stdout.strip() or None
    expected_service = render_linux_service_unit(tier, machine=machine, home=home)
    expected_timer = render_linux_timer_unit(tier)
    actual_service: str | None
    actual_timer: str | None
    try:
        actual_service = service_path.read_text(encoding="utf-8")
        actual_timer = timer_path.read_text(encoding="utf-8")
    except OSError:
        actual_service = actual_timer = None
    matching = enabled and actual_service == expected_service and actual_timer == expected_timer
    spec = TIER_SPECS[tier]
    return ScheduledTaskSnapshot(
        task_name=task_name,
        present=True,
        enabled=enabled,
        state=state,
        logon_type="systemd-user",
        description=task_description(tier),
        execute=task_binstub_path(home),
        arguments=" ".join(
            _systemd_quote(part)
            for part in _task_command_parts(tier, machine=machine, home=home)[1:]
        ),
        working_directory=task_working_directory(home),
        trigger_kind=spec.schedule_kind,
        trigger_value=spec.schedule_value,
        matching=matching,
    )


def register_systemd_timer(
    tier: str,
    *,
    machine: str | None = None,
    runner: SchedulerRunner,
    resolve_binary: Callable[[str], str | None],
    home: Path | None = None,
) -> CommandOutcome:
    require_linux_retirement(
        "self", _modules[__name__], tier, runner=runner, home=home,
    )
    unit_dir = _linux_unit_dir(home)
    unit_dir.mkdir(parents=True, exist_ok=True)
    _linux_service_unit_path(tier, home).write_text(
        render_linux_service_unit(tier, machine=machine, home=home), encoding="utf-8"
    )
    _linux_timer_unit_path(tier, home).write_text(render_linux_timer_unit(tier), encoding="utf-8")
    reloaded = runner(["systemctl", "--user", "daemon-reload"], timeout=60)
    if reloaded.returncode != 0:
        return reloaded
    return runner(["systemctl", "--user", "enable", "--now", _linux_timer_name(tier)], timeout=60)


def unregister_systemd_timer(
    tier: str,
    *,
    runner: SchedulerRunner,
    resolve_binary: Callable[[str], str | None],
    home: Path | None = None,
    machine: str | None = None,
) -> CommandOutcome:
    require_linux_retirement(
        "self", _modules[__name__], tier, runner=runner, home=home, machine=machine,
    )
    timer_name = _linux_timer_name(tier)
    disabled = runner(["systemctl", "--user", "disable", "--now", timer_name], timeout=60)
    if disabled.returncode != 0:
        return disabled
    service_path = _linux_service_unit_path(tier, home)
    timer_path = _linux_timer_unit_path(tier, home)
    if service_path.exists():
        service_path.unlink()
    if timer_path.exists():
        timer_path.unlink()
    return runner(["systemctl", "--user", "daemon-reload"], timeout=60)


def _reconcile_linux_timer(
    tier: str,
    *,
    desired_present: bool,
    machine: str | None = None,
    runner: SchedulerRunner,
    resolve_binary: Callable[[str], str | None],
    record_task_config: TaskConfigWriter,
    home: Path | None = None,
) -> ScheduledTaskReconcileResult:
    desired_state = "present" if desired_present else "absent"
    if not linux_systemd_user_available(resolve_binary=resolve_binary, runner=runner):
        return ScheduledTaskReconcileResult(
            tier=tier,
            desired_state=desired_state,
            status="skipped" if desired_present else "error",
            changed=False,
            detail=(
                "no reachable systemd --user manager on this host; self-update "
                "scheduling is unavailable here (Windows uses Scheduled Tasks; "
                "Linux/WSL needs a running `systemctl --user` session)"
            ),
        )
    snapshot = query_systemd_timer(
        tier, machine=machine, runner=runner, resolve_binary=resolve_binary, home=home
    )
    try:
        if desired_present:
            if snapshot.present and snapshot.matching:
                record_task_config(
                    home, tier, installed=True, opted_in=True, attempted_elevation=False
                )
                return ScheduledTaskReconcileResult(
                    tier=tier,
                    desired_state=desired_state,
                    status="ok",
                    changed=False,
                    detail="systemd --user timer is already registered",
                    snapshot=snapshot,
                )
            require_linux_retirement(
                "self", _modules[__name__], tier, runner=runner, home=home,
            )
            registered = register_systemd_timer(
                tier, machine=machine, runner=runner, resolve_binary=resolve_binary, home=home
            )
            if registered.returncode != 0:
                raise RuntimeError(
                    registered.output or f"failed to register systemd timer {snapshot.task_name!r}"
                )
            current = query_systemd_timer(
                tier, machine=machine, runner=runner, resolve_binary=resolve_binary, home=home
            )
            record_task_config(
                home, tier, installed=True, opted_in=True, attempted_elevation=False
            )
            return ScheduledTaskReconcileResult(
                tier=tier,
                desired_state=desired_state,
                status="changed",
                changed=True,
                detail="registered the systemd --user timer",
                snapshot=current,
            )
        require_linux_retirement(
            "self", _modules[__name__], tier, runner=runner, home=home, machine=machine,
        )
        snapshot.present = any(
            path.exists() or path.is_symlink() for path in (
                _linux_service_unit_path(tier, home), _linux_timer_unit_path(tier, home),
            )
        )
        if not snapshot.present:
            record_task_config(
                home, tier, installed=False, opted_in=False, attempted_elevation=False
            )
            return ScheduledTaskReconcileResult(
                tier=tier,
                desired_state=desired_state,
                status="ok",
                changed=False,
                detail="systemd --user timer is already absent",
                snapshot=snapshot,
            )
        removed = unregister_systemd_timer(
            tier, runner=runner, resolve_binary=resolve_binary, home=home, machine=machine,
        )
        if removed.returncode != 0:
            raise RuntimeError(
                removed.output or f"failed to remove systemd timer {snapshot.task_name!r}"
            )
        record_task_config(home, tier, installed=False, opted_in=False, attempted_elevation=False)
        snapshot.present = False
        snapshot.enabled = False
        snapshot.matching = False
        return ScheduledTaskReconcileResult(
            tier=tier,
            desired_state=desired_state,
            status="changed",
            changed=True,
            detail="removed the systemd --user timer",
            snapshot=snapshot,
        )
    except RetirementBusy as exc:
        return ScheduledTaskReconcileResult(
            tier=tier, desired_state=desired_state, status="deferred",
            changed=False, detail=str(exc), snapshot=snapshot,
        )
    except Exception as exc:
        return ScheduledTaskReconcileResult(
            tier=tier,
            desired_state=desired_state,
            status="error",
            changed=False,
            detail=str(exc),
            snapshot=snapshot,
        )


def _linux_timer_status(
    tier: str,
    *,
    opted_in: bool,
    machine: str | None = None,
    runner: SchedulerRunner,
    resolve_binary: Callable[[str], str | None],
    home: Path | None = None,
) -> ScheduledTaskStatus:
    observed = tier_status(home, tier)
    if not linux_systemd_user_available(resolve_binary=resolve_binary, runner=runner):
        return ScheduledTaskStatus(
            tier=tier,
            opted_in=opted_in,
            task_name=_linux_timer_name(tier),
            registered=False,
            enabled=None,
            matching=False,
            state=None,
            detail=(
                "no reachable systemd --user manager on this host; self-update "
                "scheduling is unavailable here"
            ),
            last_attempt=observed.last_attempt,
            last_success=observed.last_success,
        )
    snapshot = query_systemd_timer(
        tier, machine=machine, runner=runner, resolve_binary=resolve_binary, home=home
    )
    if not snapshot.present:
        detail = "systemd --user timer is not registered"
    elif snapshot.matching:
        detail = "systemd --user timer is registered"
    else:
        detail = "systemd --user timer is present but does not match the expected definition"
    return ScheduledTaskStatus(
        tier=tier,
        opted_in=opted_in,
        task_name=snapshot.task_name,
        registered=snapshot.present,
        enabled=snapshot.enabled,
        matching=snapshot.matching,
        state=snapshot.state,
        detail=detail,
        last_attempt=observed.last_attempt,
        last_success=observed.last_success,
    )


def reconcile_scheduled_task(
    tier: str,
    *,
    desired_present: bool,
    machine: str | None = None,
    runner: SchedulerRunner,
    resolve_binary: Callable[[str], str | None],
    record_task_config: TaskConfigWriter,
    home: Path | None = None,
) -> ScheduledTaskReconcileResult:
    if sys.platform == "linux":
        return _reconcile_linux_timer(
            tier,
            desired_present=desired_present,
            machine=machine,
            runner=runner,
            resolve_binary=resolve_binary,
            record_task_config=record_task_config,
            home=home,
        )
    if sys.platform != "win32":
        return ScheduledTaskReconcileResult(
            tier=tier,
            desired_state="present" if desired_present else "absent",
            status="skipped",
            changed=False,
            detail=(
                f"self-update scheduling is not supported on {sys.platform!r} -- "
                "only Windows (Scheduled Tasks) and Linux/WSL (systemd --user "
                "timers) are supported"
            ),
        )
    snapshot = query_scheduled_task(
        tier,
        machine=machine,
        runner=runner,
        resolve_binary=resolve_binary,
        home=home,
    )
    desired_state = "present" if desired_present else "absent"
    try:
        if desired_present:
            if snapshot.present and snapshot.matching:
                if snapshot.enabled is False:
                    enabled = enable_scheduled_task(
                        tier, runner=runner, resolve_binary=resolve_binary,
                        home=home, machine=machine,
                    )
                    if enabled.returncode != 0:
                        raise RuntimeError(
                            enabled.output
                            or f"failed to enable Scheduled Task {snapshot.task_name!r}"
                        )
                    snapshot.enabled = True
                    record_task_config(
                        home, tier, installed=True, opted_in=True, attempted_elevation=False
                    )
                    return ScheduledTaskReconcileResult(
                        tier=tier,
                        desired_state=desired_state,
                        status="changed",
                        changed=True,
                        detail="enabled the existing Scheduled Task",
                        snapshot=snapshot,
                    )
                record_task_config(
                    home, tier, installed=True, opted_in=True, attempted_elevation=False
                )
                return ScheduledTaskReconcileResult(
                    tier=tier,
                    desired_state=desired_state,
                    status="ok",
                    changed=False,
                    detail="Scheduled Task is already registered",
                    snapshot=snapshot,
                )
            require_windows_retirement(
                "self", _modules[__name__], snapshot, tier, home=home,
            )
            registered = register_scheduled_task(
                tier,
                machine=machine,
                runner=runner,
                resolve_binary=resolve_binary,
                home=home,
            )
            if registered.returncode == 0:
                current = query_scheduled_task(
                    tier,
                    machine=machine,
                    runner=runner,
                    resolve_binary=resolve_binary,
                    home=home,
                )
                record_task_config(
                    home, tier, installed=True, opted_in=True, attempted_elevation=False
                )
                return ScheduledTaskReconcileResult(
                    tier=tier,
                    desired_state=desired_state,
                    status="changed",
                    changed=True,
                    detail="registered the Scheduled Task",
                    snapshot=current,
                )
            if _looks_like_access_denied(registered.output):
                detail = scheduled_task_retry_message(
                    tier, existing=snapshot.present, machine=machine
                )
                record_task_config(
                    home, tier, installed=snapshot.present, opted_in=True, attempted_elevation=True
                )
                return ScheduledTaskReconcileResult(
                    tier=tier,
                    desired_state=desired_state,
                    status="deferred",
                    changed=False,
                    detail=detail,
                    snapshot=snapshot,
                    commands=[install_retry_command(tier, machine=machine)],
                    attempted_elevation=True,
                )
            raise RuntimeError(
                registered.output or f"failed to register Scheduled Task {snapshot.task_name!r}"
            )
        require_windows_retirement(
            "self", _modules[__name__], snapshot, tier, home=home, machine=machine,
        )
        if not snapshot.present:
            record_task_config(
                home, tier, installed=False, opted_in=False, attempted_elevation=False
            )
            return ScheduledTaskReconcileResult(
                tier=tier,
                desired_state=desired_state,
                status="ok",
                changed=False,
                detail="Scheduled Task is already absent",
                snapshot=snapshot,
            )
        removed = unregister_scheduled_task(
            tier, runner=runner, resolve_binary=resolve_binary, home=home, machine=machine,
        )
        if removed.returncode != 0:
            raise RuntimeError(
                removed.output or f"failed to remove Scheduled Task {snapshot.task_name!r}"
            )
        record_task_config(home, tier, installed=False, opted_in=False, attempted_elevation=False)
        snapshot.present = False
        snapshot.enabled = False
        snapshot.matching = False
        return ScheduledTaskReconcileResult(
            tier=tier,
            desired_state=desired_state,
            status="changed",
            changed=True,
            detail="removed the Scheduled Task",
            snapshot=snapshot,
        )
    except RetirementBusy as exc:
        return ScheduledTaskReconcileResult(
            tier=tier, desired_state=desired_state, status="deferred",
            changed=False, detail=str(exc), snapshot=snapshot,
        )
    except Exception as exc:
        return ScheduledTaskReconcileResult(
            tier=tier,
            desired_state=desired_state,
            status="error",
            changed=False,
            detail=str(exc),
            snapshot=snapshot,
        )


def scheduled_task_status(
    tier: str,
    *,
    opted_in: bool,
    machine: str | None = None,
    runner: SchedulerRunner,
    resolve_binary: Callable[[str], str | None],
    home: Path | None = None,
) -> ScheduledTaskStatus:
    observed = tier_status(home, tier)
    if sys.platform == "linux":
        return _linux_timer_status(
            tier,
            opted_in=opted_in,
            machine=machine,
            runner=runner,
            resolve_binary=resolve_binary,
            home=home,
        )
    if sys.platform != "win32":
        return ScheduledTaskStatus(
            tier=tier,
            opted_in=opted_in,
            task_name=TIER_SPECS[tier].task_name,
            registered=False,
            enabled=None,
            matching=False,
            state=None,
            detail=(
                f"self-update scheduling is not supported on {sys.platform!r} -- "
                "only Windows (Scheduled Tasks) and Linux/WSL (systemd --user "
                "timers) are supported"
            ),
            last_attempt=observed.last_attempt,
            last_success=observed.last_success,
        )
    snapshot = query_scheduled_task(
        tier,
        machine=machine,
        runner=runner,
        resolve_binary=resolve_binary,
        home=home,
    )
    if not snapshot.present:
        detail = "Scheduled Task is not registered"
    elif snapshot.matching:
        detail = "Scheduled Task is registered"
    else:
        detail = "Scheduled Task is present but does not match the expected definition"
    return ScheduledTaskStatus(
        tier=tier,
        opted_in=opted_in,
        task_name=TIER_SPECS[tier].task_name,
        registered=snapshot.present,
        enabled=snapshot.enabled,
        matching=snapshot.matching,
        state=snapshot.state,
        detail=detail,
        last_attempt=observed.last_attempt,
        last_success=observed.last_success,
    )
