"""Bounded fault-module metadata for Python faults owned by one TTY witness."""

from __future__ import annotations

import base64
import json
import ntpath
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import TypedDict, cast

_FILETIME_EPOCH = 116444736000000000
_PROVIDER = "Application Error"
_FAULT_CODE = "c0000005"
_OUTPUT_LIMIT = 8 << 10
_MAX_EVENTS = 16


class FaultOwner(TypedDict):
    birth: int
    image: str


def filetime_now() -> int:
    return time.time_ns() // 100 + _FILETIME_EPOCH


def _validated_events(
    value: object, owners: dict[int, FaultOwner], earliest: int, latest: int,
) -> list[dict[str, int | str]]:
    if not isinstance(value, list) or len(value) > _MAX_EVENTS:
        raise ValueError("Invalid native fault event envelope")
    expected = {"pid", "birth", "image", "event_time", "provider", "id",
                "module", "module_version", "exception", "offset"}
    fields = {
        "module": r"[A-Za-z0-9_.-]{1,128}", "module_version": r"[0-9.]{0,64}",
        "exception": _FAULT_CODE, "offset": r"[0-9a-f]{1,16}",
    }
    accepted: list[dict[str, int | str]] = []
    seen: set[int] = set()
    for row in value:
        if not isinstance(row, dict) or set(row) != expected:
            raise ValueError("Unexpected native fault metadata")
        pid = row["pid"]
        if type(pid) is not int or pid not in owners or pid in seen:
            raise ValueError("Native fault metadata belongs to another process or is duplicated")
        owner = owners[pid]
        if (
            type(row["birth"]) is not int or row["birth"] != owner["birth"]
            or not isinstance(row["image"], str) or not ntpath.isabs(row["image"])
            or ntpath.normcase(ntpath.normpath(row["image"])) != ntpath.normcase(ntpath.normpath(owner["image"]))
            or row["provider"] != _PROVIDER or type(row["id"]) is not int or row["id"] != 1000
            or type(row["event_time"]) is not int
            or not max(earliest, owner["birth"]) <= row["event_time"] <= latest
        ):
            raise ValueError("Native fault metadata does not match the owned process incarnation")
        if any(not isinstance(row[key], str) or re.fullmatch(pattern, row[key]) is None
               for key, pattern in fields.items()):
            raise ValueError("Invalid native fault metadata field")
        seen.add(pid)
        accepted.append({"pid": pid, "birth": owner["birth"], **{key: row[key] for key in fields}})
    return accepted


_QUERY = r"""
$ErrorActionPreference = 'Stop'
$config = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__CONFIG__')) | ConvertFrom-Json -AsHashtable
$started = [DateTime]::FromFileTimeUtc([Int64]$config.earliest)
$ended = [DateTime]::FromFileTimeUtc([Int64]$config.latest)
function EventNumber([string]$value) {
    if ($value -match '^0x[0-9a-f]{1,16}$') { return [Convert]::ToUInt64($value.Substring(2), 16) }
    if ($value -match '^[0-9]{1,20}$') { return [UInt64]$value }
    throw 'Invalid event number'
}
try {
    $events = @(Get-WinEvent -FilterHashtable @{
        LogName = 'Application'; ProviderName = 'Application Error'; Id = 1000
        StartTime = $started; EndTime = $ended
    } -MaxEvents 32 -ErrorAction Stop)
} catch {
    if ($_.FullyQualifiedErrorId -notlike 'NoMatchingEventsFound*') { throw 'Application Error lookup failed' }
    $events = @()
}
$rows = @()
$seen = @{}
foreach ($event in $events) {
    if ($event.ProviderName -cne 'Application Error' -or $event.Id -ne 1000 -or -not $event.TimeCreated) { continue }
    $stamp = $event.TimeCreated.ToFileTimeUtc()
    if ($stamp -lt $config.earliest -or $stamp -gt $config.latest) { continue }
    $data = @{}
    foreach ($item in ([xml]$event.ToXml()).Event.EventData.Data) {
        $data[[string]$item.Name] = [string]$item.InnerText
    }
    try {
        $faultPid = EventNumber $data['ProcessId']
        $birth = EventNumber $data['ProcessCreationTime']
    } catch { continue }
    $key = [string]$faultPid
    if ($seen.ContainsKey($key) -or -not $config.owners.ContainsKey($key)) { continue }
    $owned = $config.owners[$key]
    if ($birth -ne [UInt64]$owned.birth -or $stamp -lt $birth -or $data['AppPath'] -ine $owned.image) { continue }
    $code = ([string]$data['ExceptionCode'] -replace '^0x', '').ToLowerInvariant()
    $module = [IO.Path]::GetFileName([string]$data['ModuleName'])
    $version = [string]$data['ModuleVersion']
    $offset = ([string]$data['FaultingOffset'] -replace '^0x', '').ToLowerInvariant()
    if ($code -ne 'c0000005' -or $module -notmatch '^[A-Za-z0-9_.-]{1,128}$' -or $offset -notmatch '^[0-9a-f]{1,16}$') { continue }
    if ($version -notmatch '^[0-9.]{1,64}$') { $version = '' }
    $rows += @{
        pid = $faultPid; birth = $birth; image = $data['AppPath']; event_time = $stamp
        provider = $event.ProviderName; id = 1000
        module = $module; module_version = $version; exception = $code; offset = $offset
    }
    $seen[$key] = $true
    if ($rows.Count -ge 16) { break }
}
ConvertTo-Json -InputObject @($rows) -Compress
"""


def capture_fault_events(
    owners: dict[int, FaultOwner], *, earliest: int, latest: int, deadline: float,
    env: dict[str, str], project: Path,
) -> dict[str, object]:
    from agent_procutil import JobHandle
    from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned
    from plugin_test_containment import UnreapedProcessError

    shell = shutil.which("pwsh", path=env.get("PATH"))
    budget = min(5.0, deadline - time.monotonic())
    if not owners or not shell or budget <= 0:
        return {"status": "unavailable", "events": []}
    config = base64.b64encode(json.dumps({"owners": owners, "earliest": earliest, "latest": latest}).encode()).decode()
    try:
        run = run_caller_owned(
            [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _QUERY.replace("__CONFIG__", config)],
            timeout=budget, max_stdout_bytes=_OUTPUT_LIMIT, max_stderr_bytes=1024, binary=True, env=env, cwd=project,
        )
        if run.returncode or not isinstance(run.stdout, bytes) or len(run.stdout) > _OUTPUT_LIMIT:
            return {"status": "unavailable", "events": []}
        events = _validated_events(json.loads(run.stdout), owners, earliest, latest)
    except OwnedCleanupError as error:
        raise UnreapedProcessError("Native fault event query cleanup was not confirmed",
                                   job=cast("JobHandle | None", error.job)) from error
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return {"status": "unavailable", "events": []}
    return {"status": "matched" if events else "unavailable", "events": events}
