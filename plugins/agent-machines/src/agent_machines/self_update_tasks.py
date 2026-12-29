"""Unattended-scheduling management for agent-machines self-update.

Windows uses Scheduled Tasks (``schtasks``/``Register-ScheduledTask`` via
PowerShell). Linux/WSL uses per-user ``systemd`` timers through the explicitly
addressed account bus -- a common pattern for unattended per-user timers, reachable
without an active login session once ``loginctl enable-linger`` has been
set for the account. Both platforms share the same reconcile/status result
shapes so callers (the CLI, the ``self-update`` resource, and ``restore``'s
drift reconciliation) never branch on platform themselves.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from sys import modules as _modules
from typing import Any, Callable

from configuration_context.footprint import application_root

from .linux_scheduler_preflight import read_linux_scheduler_presence
from .scheduler_retirement import (
    CommandOutcome, RetirementBusy, SchedulerRunner, TaskConfigWriter,
)
from .scheduler_retirement import (
    WINDOWS_MUTATION_MARKER, RetirementPartialMutation, RetirementRefused,
    require_windows_retirement, run_windows_scheduler_command, windows_definition_owned,
    windows_mutation_guard_script, windows_mutation_script,
    windows_retirement_script, windows_task_snapshot,
)
from .windows_scheduler_query import windows_scheduler_observation_script
from .windows_scheduler_registration import windows_registration_script
from .self_update_state import TIER_SPECS, tier_status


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
    definition_verified: bool = True
    task_path: str | None = None
    action_count: int | None = None
    trigger_count: int | None = None
    run_level: str | None = None
    observed_user: str | None = None
    observed_computer: str | None = None
    observed_user_sid: str | None = None
    principal_sid: str | None = None
    user_id: str | None = None
    start_boundary: str | None = None
    end_boundary: str | None = None
    repetition_seconds: int | None = None
    execution_limit_seconds: int | None = None
    random_delay_seconds: int | None = None
    disallow_start_if_on_batteries: bool | None = None
    stop_if_going_on_batteries: bool | None = None
    start_when_available: bool | None = None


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


_SAFE_WINDOWS_MACHINE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._:@+-]*$")


def is_safe_windows_machine_selector(machine: str | None) -> bool:
    """Return True when ``machine`` can be passed literally through ``cmd.exe /c``."""
    return not machine or bool(_SAFE_WINDOWS_MACHINE_RE.fullmatch(machine))


def require_safe_windows_machine_selector(machine: str | None) -> None:
    if not is_safe_windows_machine_selector(machine):
        raise ValueError(
            f"machine selector {machine!r} contains characters that cannot be passed "
            "safely as a literal Windows Scheduled Task cmd.exe argument"
        )


def task_description(tier: str) -> str:
    if tier == "watchdog":
        return "agent-machines unattended self-update watchdog (hourly dtssh liveness)"
    if tier == "ssh":
        return "agent-machines unattended self-update ssh (hourly SSH driver convergence)"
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
    script: str, *, runner: SchedulerRunner, resolve_binary: Callable[[str], str | None],
    timeout: int = 300, mutation: bool = False,
) -> CommandOutcome:
    return run_windows_scheduler_command(
        [
            _powershell_binary(resolve_binary),
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            script,
        ],
        runner=runner, timeout=timeout, mutation=mutation,
    )


def task_definition_matches(
    snapshot: ScheduledTaskSnapshot,
    tier: str,
    *,
    machine: str | None = None,
    home: Path | None = None,
) -> bool:
    from .windows_task_policy import (
        default_policy_path,
        effective_logon_type,
        expected_principal_logon_type,
    )

    expected_logon = expected_principal_logon_type(
        effective_logon_type(default_policy_path(home))
    )
    return (
        snapshot.present
        and snapshot.logon_type == expected_logon
        and (snapshot.arguments or "").casefold()
        == task_action_arguments(tier, home=home, machine=machine).casefold()
        and windows_definition_owned(
            "self", _modules[__name__], snapshot, tier, home=home, machine=machine,
            expected_user=snapshot.observed_user,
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
    observed_user = payload.get("observed_user")
    if not isinstance(observed_user, str) or not observed_user.strip():
        raise RuntimeError("current scheduler principal cannot be verified")
    snapshot.observed_user = observed_user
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
    script = windows_scheduler_observation_script(task_name)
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
    require_safe_windows_machine_selector(machine)
    tasks = _modules[__name__]
    snapshot = query_scheduled_task(
        tier, runner=runner, resolve_binary=resolve_binary,
        home=home, machine=machine,
    )
    require_windows_retirement(
        "self", snapshot, tier, home=home, expected_user=snapshot.observed_user,
    )
    script = windows_registration_script(
        "self", tasks, tier, snapshot, home=home, machine=machine,
    )
    return _run_powershell(
        script, runner=runner, resolve_binary=resolve_binary, timeout=300, mutation=True,
    )


def enable_scheduled_task(
    tier: str, *, runner: SchedulerRunner, resolve_binary: Callable[[str], str | None],
    home: Path | None = None, machine: str | None = None,
) -> CommandOutcome:
    snapshot = query_scheduled_task(
        tier, runner=runner, resolve_binary=resolve_binary, home=home, machine=machine,
    )
    require_windows_retirement(
        "self", snapshot, tier, home=home, machine=machine,
        expected_user=snapshot.observed_user,
    )
    if not snapshot.present:
        raise RuntimeError("Scheduled Task is absent; cannot enable it")
    task_name = TIER_SPECS[tier].task_name
    guard = windows_mutation_guard_script(
        "self", _modules[__name__], tier, snapshot, home=home, machine=machine,
    )
    script = windows_mutation_script("self", tier, guard + "\n" + f"""
if (-not (Get-Command Enable-ScheduledTask -ErrorAction SilentlyContinue)) {{
  throw 'ScheduledTasks cmdlets are unavailable'
}}
Write-Output '{WINDOWS_MUTATION_MARKER}'
Enable-ScheduledTask -TaskName {_ps_literal(task_name)} -TaskPath '\\' -ErrorAction Stop | Out-Null
""".strip())
    return _run_powershell(
        script, runner=runner, resolve_binary=resolve_binary, timeout=180, mutation=True,
    )


def unregister_scheduled_task(
    tier: str, *, runner: SchedulerRunner, resolve_binary: Callable[[str], str | None],
    home: Path | None = None, machine: str | None = None, allow_unscoped: bool = False,
) -> CommandOutcome:
    tasks = _modules[__name__]
    snapshot = query_scheduled_task(
        tier, runner=runner, resolve_binary=resolve_binary, home=home, machine=machine,
    )
    require_windows_retirement(
        "self", snapshot, tier, home=home, machine=machine, expected_user=snapshot.observed_user,
        allow_unscoped=allow_unscoped,
    )
    script = windows_retirement_script(
        "self", tasks, tier, snapshot, home=home, machine=machine, allow_unscoped=allow_unscoped,
    )
    return _run_powershell(
        script, runner=runner, resolve_binary=resolve_binary, timeout=180, mutation=True,
    )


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
    tier: str, *, machine: str | None = None, home: Path | None = None, legacy: bool = False,
) -> str:
    base = home if home is not None else Path.home()
    application = None if legacy else application_root("agent-machines", origin=__file__)
    directory = task_working_directory(home)
    if application is not None:
        directory = str(application).replace("%", "%%")
    local_bin = base / ".local" / "bin"
    path_value = f"PATH={local_bin}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    return (
        "[Unit]\n"
        f"Description={task_description(tier)}\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={directory}\n"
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


def linux_systemd_user_available(*, resolve_binary: Callable[[str], str | None], runner: SchedulerRunner) -> bool:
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
    try:
        observed = read_linux_scheduler_presence("self", tier, home=home)
    except (OSError, ValueError, RuntimeError):
        return ScheduledTaskSnapshot(
            task_name=task_name, present=True, unavailable=True, definition_verified=False,
        )
    present = observed.definition_present or observed.loaded or observed.activation_present
    return ScheduledTaskSnapshot(
        task_name=task_name, present=present,
        enabled=None if present else False,
        state=None if observed.loaded else "inactive",
        logon_type="systemd-user", definition_verified=not present,
    )


def register_systemd_timer(
    tier: str,
    *,
    machine: str | None = None,
    runner: SchedulerRunner,
    resolve_binary: Callable[[str], str | None],
    home: Path | None = None,
) -> CommandOutcome:
    from .linux_scheduler_registration import register_linux_scheduler

    return register_linux_scheduler("self", tier, home=home, machine=machine)


def unregister_systemd_timer(
    tier: str,
    *,
    runner: SchedulerRunner,
    resolve_binary: Callable[[str], str | None],
    home: Path | None = None,
    machine: str | None = None,
    allow_unscoped: bool = False,
) -> CommandOutcome:
    from .linux_scheduler_retirement import retire_linux_scheduler

    return retire_linux_scheduler(
        "self", tier, home=home, machine=machine, allow_unscoped=allow_unscoped,
    )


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
    from .linux_scheduler_registration import LinuxSchedulerUnavailable

    desired_state = "present" if desired_present else "absent"
    snapshot = query_systemd_timer(
        tier, machine=machine, runner=runner, resolve_binary=resolve_binary, home=home
    )
    changed = False
    try:
        if desired_present:
            registered = register_systemd_timer(
                tier, machine=machine, runner=runner, resolve_binary=resolve_binary, home=home
            )
            changed = bool(getattr(registered, "changed", True))
            if registered.returncode != 0:
                raise RuntimeError(
                    registered.output or f"failed to register systemd timer {snapshot.task_name!r}"
                )
            current = ScheduledTaskSnapshot(
                task_name=snapshot.task_name, present=True, enabled=True,
                state="active", logon_type="systemd-user", matching=True,
            )
            record_task_config(
                home, tier, installed=True, opted_in=True, attempted_elevation=False
            )
            return ScheduledTaskReconcileResult(
                tier=tier,
                desired_state=desired_state,
                status="changed",
                changed=changed,
                detail="registered the systemd --user timer",
                snapshot=current,
            )
        removed = unregister_systemd_timer(
            tier, runner=runner, resolve_binary=resolve_binary, home=home, machine=machine,
            allow_unscoped=True,
        )
        changed = bool(getattr(removed, "changed", True))
        if removed.returncode != 0:
            raise RuntimeError(
                removed.output or f"failed to remove systemd timer {snapshot.task_name!r}"
            )
        record_task_config(home, tier, installed=False, opted_in=False, attempted_elevation=False)
        snapshot.present = False
        snapshot.enabled = False
        snapshot.matching = False
        snapshot.unavailable = False
        snapshot.definition_verified = True
        snapshot.state = "inactive"
        return ScheduledTaskReconcileResult(
            tier=tier,
            desired_state=desired_state,
            status="changed" if changed else "ok",
            changed=changed,
            detail="removed the systemd --user timer" if changed else "systemd --user timer is already absent",
            snapshot=snapshot,
        )
    except LinuxSchedulerUnavailable as exc:
        return ScheduledTaskReconcileResult(
            tier=tier, desired_state=desired_state, status="skipped",
            changed=False, detail=str(exc), snapshot=snapshot,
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
            changed=bool(getattr(exc, "changed", changed)),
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
    snapshot = query_systemd_timer(
        tier, machine=machine, runner=runner, resolve_binary=resolve_binary, home=home
    )
    if snapshot.unavailable or not snapshot.definition_verified:
        detail = "systemd --user timer definition/activity could not be verified"
    elif not snapshot.present:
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


def reconcile_scheduled_task(tier: str, *, desired_present: bool, machine: str | None=None, runner: SchedulerRunner, resolve_binary: Callable[[str], str | None], record_task_config: TaskConfigWriter, home: Path | None=None) -> ScheduledTaskReconcileResult:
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
    desired_state = "present" if desired_present else "absent"
    snapshot = None
    changed = False
    try:
        if desired_present:
            require_safe_windows_machine_selector(machine)
        snapshot = query_scheduled_task(
            tier, machine=machine, runner=runner, resolve_binary=resolve_binary, home=home,
        )
        if desired_present:
            if snapshot.present and snapshot.matching:
                if snapshot.enabled is False:
                    enabled = enable_scheduled_task(
                        tier, runner=runner, resolve_binary=resolve_binary,
                        home=home, machine=machine,
                    )
                    changed = (
                        enabled.returncode == 0
                        or WINDOWS_MUTATION_MARKER in enabled.stdout.splitlines()
                    )
                    if enabled.returncode != 0:
                        raise RuntimeError(
                            enabled.output
                            or f"failed to enable Scheduled Task {snapshot.task_name!r}"
                        )
                    snapshot = query_scheduled_task(
                        tier, runner=runner, resolve_binary=resolve_binary, home=home,
                        machine=machine,
                    )
                    if not snapshot.present or not snapshot.matching or snapshot.enabled is not True:
                        raise RetirementPartialMutation("enabled Scheduled Task could not be verified")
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
                if snapshot.enabled is not True:
                    raise RetirementRefused("Scheduled Task enablement cannot be verified")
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
                "self", snapshot, tier, home=home, expected_user=snapshot.observed_user,
            )
            registered = register_scheduled_task(
                tier,
                machine=machine,
                runner=runner,
                resolve_binary=resolve_binary,
                home=home,
            )
            changed = (
                registered.returncode == 0
                or WINDOWS_MUTATION_MARKER in registered.stdout.splitlines()
            )
            if registered.returncode == 0:
                current = query_scheduled_task(
                    tier,
                    machine=machine,
                    runner=runner,
                    resolve_binary=resolve_binary,
                    home=home,
                )
                if not current.present or not current.matching or current.enabled is not True:
                    raise RetirementPartialMutation("registered Scheduled Task could not be verified")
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
            if changed:
                raise RetirementPartialMutation(
                    (registered.output or "Scheduled Task registration failed")
                    + "; scheduler mutation started; inspect the possibly partial registration"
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
            "self", snapshot, tier, home=home, machine=machine,
            expected_user=snapshot.observed_user, allow_unscoped=True,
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
            allow_unscoped=True,
        )
        changed = (
            removed.returncode == 0
            or WINDOWS_MUTATION_MARKER in removed.stdout.splitlines()
        )
        if removed.returncode != 0:
            raise RuntimeError(
                removed.output or f"failed to remove Scheduled Task {snapshot.task_name!r}"
            )
        snapshot = query_scheduled_task(
            tier, runner=runner, resolve_binary=resolve_binary, home=home, machine=machine,
        )
        if snapshot.present:
            raise RetirementPartialMutation("Scheduled Task removal could not be verified")
        record_task_config(home, tier, installed=False, opted_in=False, attempted_elevation=False)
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
            changed=changed or bool(getattr(exc, "changed", False)),
            detail=str(exc),
            snapshot=snapshot,
        )


def scheduled_task_status(tier: str, *, opted_in: bool, machine: str | None=None, runner: SchedulerRunner, resolve_binary: Callable[[str], str | None], home: Path | None=None) -> ScheduledTaskStatus:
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
