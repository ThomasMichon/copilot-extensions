"""Compile present-task root-scoped observation guards without mutation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .scheduler_retirement import (
    RetirementBusy,
    RetirementRefused,
    _retirement_tasks,
    windows_definition_owned,
)
from .windows_scheduler_query import (
    _DEFINITION_FIELDS,
    _ps_literal,
    _windows_task_definition_script,
)


def _ps_value(value: object) -> str:
    if type(value) is bool:
        return "$true" if value else "$false"
    if type(value) is int:
        return str(value)
    if isinstance(value, str):
        return _ps_literal(value)
    raise RetirementRefused("Scheduled Task guard requires complete typed definition evidence")


def windows_present_task_guard_script(
    kind: str,
    snapshot: Any,
    tier: str,
    *,
    home: Path | None,
    machine: str | None = None,
    expected_user: str | None = None,
    allow_unscoped: bool = False,
) -> str:
    """Compile a fresh, exact present-definition check, not retirement admission.

    The lifecycle caller owns serialization, locks, role/generation checks and
    mutation-time execution. This guard neither admits absence nor mutates a task.
    """
    tasks = _retirement_tasks(kind)
    if getattr(snapshot, "unavailable", False) is not False:
        raise RetirementRefused("Scheduled Task guard availability cannot be verified")
    if getattr(snapshot, "present", None) is not True:
        raise RetirementRefused("Scheduled Task guard requires a present definition")
    try:
        owned = windows_definition_owned(
            kind, tasks, snapshot, tier, home=home, machine=machine,
            expected_user=expected_user, allow_unscoped=allow_unscoped,
        )
    except AttributeError as exc:
        raise RetirementRefused("Scheduled Task guard definition is incomplete") from exc
    if not owned:
        raise RetirementRefused("Scheduled Task guard requires an exact owned definition")
    state = getattr(snapshot, "state", None)
    if state in ("Running", "Queued"):
        raise RetirementBusy(f"Scheduled Task is {state}")
    if state not in ("Ready", "Disabled") or type(getattr(snapshot, "enabled", None)) is not bool:
        raise RetirementRefused("Scheduled Task guard inactivity cannot be verified")
    fields = "\n".join(
        f"  {name} = {_ps_value(getattr(snapshot, name, None))}" for name in _DEFINITION_FIELDS
    )
    query = _windows_task_definition_script(
        snapshot.task_name, ambiguity_error="multiple same-name tasks cannot be guarded",
        require_boolean_enabled=True, root_only=True,
    )
    principal_sid = getattr(snapshot, "principal_sid", None)
    sid_guard = ""
    if isinstance(principal_sid, str) and principal_sid:
        sid_guard = f"""
$guardScheduler = New-Object -ErrorAction Stop -ComObject 'Schedule.Service'
$guardScheduler.Connect()
$guardTask = $guardScheduler.GetFolder('\\').GetTask({_ps_literal(snapshot.task_name)})
$guardXml = [xml]$guardTask.Xml
$guardPrincipals = @($guardXml.Task.Principals.Principal | Where-Object {{ $null -ne $_ }})
$guardUserProp = if ($guardPrincipals.Count -eq 1) {{ $guardPrincipals[0].PSObject.Properties['UserId'] }} else {{ $null }}
if ($null -eq $guardUserProp -or -not [string]::Equals(
    [string]$guardUserProp.Value, {_ps_literal(principal_sid)},
    [StringComparison]::OrdinalIgnoreCase)) {{
  throw 'Scheduled Task principal SID changed or cannot be verified against the guarded definition'
}}"""
    return f"""
$ErrorActionPreference = 'Stop'
$expected = [ordered]@{{
{fields}
}} | ConvertTo-Json -Compress
$observed = & {{
{query}
}} | ConvertTo-Json -Compress
if (-not [string]::Equals($observed, $expected, [StringComparison]::Ordinal)) {{
  throw 'Scheduled Task changed or cannot be verified against the guarded definition'
}}{sid_guard}
""".strip()
