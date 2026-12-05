"""Scheduled-task lifecycle for agent-machines' fleet-update resource.

Mirrors ``self_update_tasks.py`` structurally (same Windows Scheduled Task /
Linux systemd --user timer lifecycle: query / register / enable / unregister
/ reconcile / status), but targets a different action entirely: instead of
``agent-machines self-update run --tier <t>``, the scheduled task invokes
``agent-machines fleet-update run --tier sweep``. That wrapper rechecks
ownership and negotiates the installed Manager before invoking its updater. Kept as an
independent module rather than folding into ``self_update_tasks.py`` so a
change to one subsystem's scheduling can never regress the other's
already-deployed, live mechanism.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from sys import modules as _modules
from typing import Any, Callable

from .fleet_update_state import TIER_SPECS as TIER_SPECS, tier_status
from .legacy_fleet_definitions import FLEET_DESCRIPTION
from .scheduler_retirement import (
    CommandOutcome, SchedulerRunner, TaskConfigWriter,
    RetirementBusy,
    require_linux_retirement,
    require_registration_policy,
    require_windows_retirement,
    windows_definition_owned,
    windows_mutation_guard_script,
    windows_retirement_script,
    windows_task_snapshot,
)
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
    """Stable AM wrapper; each firing rechecks consent and Manager capability."""
    if sys.platform == "win32":
        raw_home = home if home is not None else Path.home()
        base = PureWindowsPath(str(raw_home))
    else:
        base = home if home is not None else Path.home()
    command = "agent-machines.cmd" if sys.platform == "win32" else "agent-machines"
    return str(base / ".local" / "bin" / command)


def _task_command_parts(tier: str, *, home: Path | None = None) -> list[str]:
    # tier is accepted (and validated against TIER_SPECS) for parity with
    # self_update_tasks.py's shape and to leave room for a future
    # project-scoped tier; today's single "sweep" tier runs a global update.
    if tier not in TIER_SPECS:
        raise ValueError(f"unknown fleet-update tier: {tier}")
    return [task_binstub_path(home), "fleet-update", "run", "--tier", tier]


def task_description(tier: str) -> str:
    if tier == "sweep":
        return FLEET_DESCRIPTION
    raise ValueError(f"unknown fleet-update tier: {tier}")


def task_action_arguments(tier: str, *, home: Path | None = None) -> str:
    if sys.platform == "win32":
        command = subprocess.list2cmdline(_task_command_parts(tier, home=home))
        return f"--headless cmd.exe /c {command}"
    command = " ".join(_systemd_quote(part) for part in _task_command_parts(tier, home=home))
    return f"--headless {command}"


def task_working_directory(home: Path | None = None) -> str:
    return str(runtime_root(home))


def install_retry_command(tier: str) -> list[str]:
    return ["agent-machines", "fleet-update", "install", "--tier", tier]


def _normalize_windows_text(value: str | None) -> str:
    return (value or "").replace("/", "\\").casefold().strip()


def _task_argument_key(argument: str) -> str:
    value = argument.strip('"')
    if value.startswith("--") or value.casefold() in {"update", "fleet-update", "run", "sweep"}:
        return value
    return _normalize_windows_text(value)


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
    home: Path | None = None,
) -> bool:
    if not snapshot.present:
        return False
    try:
        arguments = shlex.split(snapshot.arguments or "", posix=False)
        expected = shlex.split(task_action_arguments(tier, home=home), posix=False)
    except ValueError:
        return False
    return (
        windows_definition_owned("fleet", _modules[__name__], snapshot, tier, home=home)
        and tuple(_task_argument_key(arg) for arg in arguments)
        == tuple(_task_argument_key(arg) for arg in expected)
    )


def _snapshot_from_payload(
    tier: str,
    payload: dict[str, Any],
    *,
    home: Path | None = None,
) -> ScheduledTaskSnapshot:
    snapshot = windows_task_snapshot(ScheduledTaskSnapshot, TIER_SPECS[tier].task_name, payload)
    snapshot.matching = task_definition_matches(snapshot, tier, home=home)
    return snapshot


def query_scheduled_task(
    tier: str,
    *,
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
if ($matches.Count -gt 1) {{ throw 'multiple same-name Scheduled Tasks; ownership is ambiguous' }}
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
    return _snapshot_from_payload(tier, payload, home=home)


def register_scheduled_task(
    tier: str,
    *,
    runner: SchedulerRunner,
    resolve_binary: Callable[[str], str | None],
    home: Path | None = None,
) -> CommandOutcome:
    tasks = _modules[__name__]
    require_registration_policy("fleet", home)
    snapshot = query_scheduled_task(tier, runner=runner, resolve_binary=resolve_binary, home=home)
    require_windows_retirement("fleet", tasks, snapshot, tier, home=home)
    script = windows_registration_script("fleet", tasks, tier, home=home)
    return _run_powershell(script, runner=runner, resolve_binary=resolve_binary, timeout=300)


def enable_scheduled_task(
    tier: str, *, runner: SchedulerRunner, resolve_binary: Callable[[str], str | None],
    home: Path | None = None,
) -> CommandOutcome:
    require_registration_policy("fleet", home)
    snapshot = query_scheduled_task(tier, runner=runner, resolve_binary=resolve_binary, home=home)
    require_windows_retirement("fleet", _modules[__name__], snapshot, tier, home=home)
    task_name = TIER_SPECS[tier].task_name
    guard = windows_mutation_guard_script("fleet", _modules[__name__], tier, home=home)
    script = guard + "\n" + f"""
if (-not (Get-Command Enable-ScheduledTask -ErrorAction SilentlyContinue)) {{
  throw 'ScheduledTasks cmdlets are unavailable'
}}
Enable-ScheduledTask -TaskName {_ps_literal(task_name)} -ErrorAction Stop | Out-Null
""".strip()
    return _run_powershell(script, runner=runner, resolve_binary=resolve_binary, timeout=180)


def unregister_scheduled_task(
    tier: str, *, runner: SchedulerRunner, resolve_binary: Callable[[str], str | None],
    home: Path | None = None,
) -> CommandOutcome:
    tasks = _modules[__name__]
    snapshot = query_scheduled_task(tier, runner=runner, resolve_binary=resolve_binary, home=home)
    require_windows_retirement("fleet", tasks, snapshot, tier, home=home)
    script = windows_retirement_script("fleet", tasks, tier, home=home)
    return _run_powershell(script, runner=runner, resolve_binary=resolve_binary, timeout=180)


def _looks_like_access_denied(text: str) -> bool:
    folded = text.casefold()
    return "access is denied" in folded or "0x80070005" in folded


def scheduled_task_retry_message(tier: str, *, existing: bool) -> str:
    action = "update the existing Scheduled Task" if existing else "install the Scheduled Task"
    command = " ".join(install_retry_command(tier))
    return (
        f"Scheduled Task registration needs elevation -- run once from an elevated "
        f"PowerShell to {action}: {command}"
    )


# --- Linux/WSL: per-user systemd timers ------------------------------------
#
# Mirrors self_update_tasks.py's Linux lifecycle (see there for the full
# rationale on the systemd --user + loginctl-linger pattern).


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
    if value and not any(ch.isspace() or ch in ('"', "'", "\\") for ch in value):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _linux_exec_start(tier: str, *, home: Path | None = None) -> str:
    parts = _task_command_parts(tier, home=home)
    return " ".join(_systemd_quote(part) for part in parts)


def render_linux_service_unit(tier: str, *, home: Path | None = None) -> str:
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
        # See self_update_tasks.py's identical comment: systemd --user's
        # manager environment lacks `~/.local/bin`, where the
        # `worktree-manager` binstub this sweep invokes -- and anything
        # `worktree-manager update` itself shells out to by bare name --
        # actually lives (confirmed live via the sibling self-update sweep's
        # own multi-day FileNotFoundError failure, same root cause). Quoted
        # as one token so a home directory containing whitespace doesn't
        # split PATH= into invalid tokens.
        f"Environment={_systemd_quote(path_value)}\n"
        f"ExecStart={_linux_exec_start(tier, home=home)}\n"
    )


def render_linux_timer_unit(tier: str) -> str:
    spec = TIER_SPECS[tier]
    schedule = (
        "OnBootSec=5min\nOnUnitActiveSec=1h\n"
        if spec.schedule_kind == "hourly"
        else "OnCalendar=*-*-* 04:00:00\n"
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
    if resolve_binary("systemctl") is None:
        return False
    try:
        result = runner(["systemctl", "--user", "is-system-running"], timeout=15)
    except Exception:
        return False
    state = result.stdout.strip()
    return state in {"running", "degraded"}


def query_systemd_timer(
    tier: str,
    *,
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
    expected_service = render_linux_service_unit(tier, home=home)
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
            _systemd_quote(part) for part in _task_command_parts(tier, home=home)[1:]
        ),
        working_directory=task_working_directory(home),
        trigger_kind=spec.schedule_kind,
        trigger_value=spec.schedule_value,
        matching=matching,
    )


def register_systemd_timer(
    tier: str,
    *,
    runner: SchedulerRunner,
    resolve_binary: Callable[[str], str | None],
    home: Path | None = None,
) -> CommandOutcome:
    require_registration_policy("fleet", home)
    require_linux_retirement(
        "fleet", _modules[__name__], tier, runner=runner, home=home,
    )
    unit_dir = _linux_unit_dir(home)
    unit_dir.mkdir(parents=True, exist_ok=True)
    _linux_service_unit_path(tier, home).write_text(
        render_linux_service_unit(tier, home=home), encoding="utf-8"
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
) -> CommandOutcome:
    require_linux_retirement(
        "fleet", _modules[__name__], tier, runner=runner, home=home,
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
                "no reachable systemd --user manager on this host; fleet-update "
                "scheduling is unavailable here (Windows uses Scheduled Tasks; "
                "Linux/WSL needs a running `systemctl --user` session)"
            ),
        )
    snapshot = query_systemd_timer(tier, runner=runner, resolve_binary=resolve_binary, home=home)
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
                "fleet", _modules[__name__], tier, runner=runner, home=home,
            )
            registered = register_systemd_timer(
                tier, runner=runner, resolve_binary=resolve_binary, home=home
            )
            if registered.returncode != 0:
                raise RuntimeError(
                    registered.output or f"failed to register systemd timer {snapshot.task_name!r}"
                )
            current = query_systemd_timer(
                tier, runner=runner, resolve_binary=resolve_binary, home=home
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
            "fleet", _modules[__name__], tier, runner=runner, home=home,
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
            tier, runner=runner, resolve_binary=resolve_binary, home=home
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
                "no reachable systemd --user manager on this host; fleet-update "
                "scheduling is unavailable here"
            ),
            last_attempt=observed.last_attempt,
            last_success=observed.last_success,
        )
    snapshot = query_systemd_timer(tier, runner=runner, resolve_binary=resolve_binary, home=home)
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
    runner: SchedulerRunner,
    resolve_binary: Callable[[str], str | None],
    record_task_config: TaskConfigWriter,
    home: Path | None = None,
) -> ScheduledTaskReconcileResult:
    if sys.platform == "linux":
        return _reconcile_linux_timer(
            tier,
            desired_present=desired_present,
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
                f"fleet-update scheduling is not supported on {sys.platform!r} -- "
                "only Windows (Scheduled Tasks) and Linux/WSL (systemd --user "
                "timers) are supported"
            ),
        )
    snapshot = query_scheduled_task(tier, runner=runner, resolve_binary=resolve_binary, home=home)
    desired_state = "present" if desired_present else "absent"
    try:
        if desired_present:
            if snapshot.present and snapshot.matching:
                if snapshot.enabled is False:
                    enabled = enable_scheduled_task(
                        tier, runner=runner, resolve_binary=resolve_binary, home=home,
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
                "fleet", _modules[__name__], snapshot, tier, home=home,
            )
            registered = register_scheduled_task(
                tier, runner=runner, resolve_binary=resolve_binary, home=home
            )
            if registered.returncode == 0:
                current = query_scheduled_task(
                    tier, runner=runner, resolve_binary=resolve_binary, home=home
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
                detail = scheduled_task_retry_message(tier, existing=snapshot.present)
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
                    commands=[install_retry_command(tier)],
                    attempted_elevation=True,
                )
            raise RuntimeError(
                registered.output or f"failed to register Scheduled Task {snapshot.task_name!r}"
            )
        require_windows_retirement(
            "fleet", _modules[__name__], snapshot, tier, home=home,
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
            tier, runner=runner, resolve_binary=resolve_binary, home=home,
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
    runner: SchedulerRunner,
    resolve_binary: Callable[[str], str | None],
    home: Path | None = None,
) -> ScheduledTaskStatus:
    observed = tier_status(home, tier)
    if sys.platform == "linux":
        return _linux_timer_status(
            tier,
            opted_in=opted_in,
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
                f"fleet-update scheduling is not supported on {sys.platform!r} -- "
                "only Windows (Scheduled Tasks) and Linux/WSL (systemd --user "
                "timers) are supported"
            ),
            last_attempt=observed.last_attempt,
            last_success=observed.last_success,
        )
    try:
        snapshot = query_scheduled_task(
            tier, runner=runner, resolve_binary=resolve_binary, home=home
        )
    except Exception as exc:
        return ScheduledTaskStatus(
            tier=tier,
            opted_in=opted_in,
            task_name=TIER_SPECS[tier].task_name,
            registered=False,
            enabled=None,
            matching=False,
            state=None,
            detail=str(exc),
            last_attempt=observed.last_attempt,
            last_success=observed.last_success,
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
        task_name=snapshot.task_name,
        registered=snapshot.present,
        enabled=snapshot.enabled,
        matching=snapshot.matching,
        state=snapshot.state,
        detail=detail,
        last_attempt=observed.last_attempt,
        last_success=observed.last_success,
    )
