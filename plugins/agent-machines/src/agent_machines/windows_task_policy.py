"""Per-machine Windows Scheduled Task logon-type policy.

Stores the host's opted-in Windows Scheduled Task ``LogonType`` preference
alongside existing per-machine selectors under ``~/.copilot-extensions/``
(matching ``install-footprint`` and ``promoted-footprint-override.json``):

    ~/.copilot-extensions/windows-task-policy.json

Schema::

    {
      "schema": "copilot-extensions.windows-task-policy",
      "version": 1,
      "logon_type": "interactive" | "s4u"
    }

When absent, the universal default is ``"interactive"`` so zero-elevation
installations require no administrator privileges. Opting a machine into
``"s4u"`` is an explicit per-machine advanced preference converged through the
``windows-task-policy`` ``agent-machines`` resource. Vault tasks always use a
limited interactive principal because they own the user's protected cache.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

POLICY_FILENAME = "windows-task-policy.json"
POLICY_SCHEMA = "copilot-extensions.windows-task-policy"
POLICY_VERSION = 1
POLICY_MAX_BYTES = 16384
VALID_LOGON_TYPES: tuple[str, ...] = ("interactive", "s4u")
DEFAULT_LOGON_TYPE = "interactive"

#: Canonical Windows Scheduled Task names owned by copilot-extensions services.
SUITE_WINDOWS_TASKS: tuple[str, ...] = (
    "Agent Bridge",
    "agent-dispatch",
    "agent-dispatch-supervisor",
    "AgentVault",
    "agent-codespaces-owner",
    "agent-index",
    "agent-logger-sync",
    "agent-machines-self-update-sweep",
    "agent-machines-fleet-update-sweep",
)

#: Prefix families covering suffixed installations and named supervisor/health profiles.
SUITE_WINDOWS_TASK_PREFIXES: tuple[str, ...] = (
    "AgentVault-",
    "agent-dispatch-",
    "agent-dispatch-supervisor-",
    "agent-machines-health-",
)

_EXPECTED_PRINCIPAL_LOGON: dict[str, str] = {
    "interactive": "Interactive",
    "s4u": "S4U",
}


class WindowsTaskPolicyError(ValueError):
    """Raised when a per-machine windows-task-policy document is malformed or unsafe."""


@dataclass(frozen=True)
class TaskLogonObservation:
    """Observed ``LogonType`` state of one installed Windows Scheduled Task."""

    name: str
    logon_type: str
    state: str = ""
    run_level: str = ""


def default_policy_path(home: Path | None = None) -> Path:
    """Return the canonical per-machine selector path under ``~/.copilot-extensions``."""
    override = os.environ.get("COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY", "").strip()
    if override:
        if home is None:
            return Path(override)
        try:
            if home.resolve() == Path.home().resolve():
                return Path(override)
        except OSError:
            pass
    base = Path.home() if home is None else home
    return base / ".copilot-extensions" / POLICY_FILENAME


def _assert_ordinary_ancestors(path: Path) -> None:
    """Reject symlinked policy files or parent directories."""
    if path.is_symlink():
        raise WindowsTaskPolicyError(f"Policy path must not be a symlink: {path}")
    for parent in (path.parent, path.parent.parent):
        if parent.is_symlink():
            raise WindowsTaskPolicyError(f"Policy parent must not be a symlink: {parent}")


def validate_logon_type(value: Any) -> str:
    """Validate and normalize a declared logon type."""
    if not isinstance(value, str):
        raise WindowsTaskPolicyError(
            f"logon_type must be one of {VALID_LOGON_TYPES}, got {type(value).__name__}"
        )
    normalized = value.strip().lower()
    if normalized not in VALID_LOGON_TYPES:
        raise WindowsTaskPolicyError(
            f"logon_type must be one of {VALID_LOGON_TYPES}, got {value!r}"
        )
    return normalized


def read_windows_task_policy(path: Path | None = None) -> str | None:
    """Read the per-machine ``logon_type`` selector, returning ``None`` if absent."""
    target = default_policy_path() if path is None else path
    _assert_ordinary_ancestors(target)
    if not target.exists():
        return None
    if not target.is_file():
        raise WindowsTaskPolicyError(f"Policy path is not a regular file: {target}")
    size = target.stat().st_size
    if size > POLICY_MAX_BYTES:
        raise WindowsTaskPolicyError(
            f"Policy file exceeds maximum size ({size} > {POLICY_MAX_BYTES}): {target}"
        )
    try:
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise WindowsTaskPolicyError(f"Invalid policy JSON in {target}: {exc}") from exc
    if not isinstance(raw, dict):
        raise WindowsTaskPolicyError(f"Policy document must be a JSON object: {target}")
    if raw.get("schema") != POLICY_SCHEMA:
        raise WindowsTaskPolicyError(
            f"Unsupported policy schema {raw.get('schema')!r}; expected {POLICY_SCHEMA!r}"
        )
    if type(raw.get("version")) is not int or raw.get("version") != POLICY_VERSION:
        raise WindowsTaskPolicyError(
            f"Unsupported policy version {raw.get('version')!r}; expected {POLICY_VERSION}"
        )
    unknown = set(raw.keys()) - {"schema", "version", "logon_type"}
    if unknown:
        raise WindowsTaskPolicyError(
            f"Unknown policy fields {sorted(unknown)} in {target}"
        )
    return validate_logon_type(raw.get("logon_type"))


def effective_logon_type(path: Path | None = None) -> str:
    """Return the effective per-machine ``logon_type``, defaulting to ``'interactive'``."""
    configured = read_windows_task_policy(path)
    return DEFAULT_LOGON_TYPE if configured is None else configured


def write_windows_task_policy(logon_type: str, path: Path | None = None) -> Path:
    """Atomically persist the per-machine ``windows-task-policy.json`` selector."""
    normalized = validate_logon_type(logon_type)
    target = default_policy_path() if path is None else path
    _assert_ordinary_ancestors(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    _assert_ordinary_ancestors(target)
    payload = {
        "schema": POLICY_SCHEMA,
        "version": POLICY_VERSION,
        "logon_type": normalized,
    }
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".windows-task-policy-", suffix=".tmp", dir=str(target.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def expected_principal_logon_type(logon_type: str) -> str:
    """Map a normalized policy ``logon_type`` to Windows Task Scheduler's principal name."""
    normalized = validate_logon_type(logon_type)
    return _EXPECTED_PRINCIPAL_LOGON[normalized]


def is_vault_task(name: str) -> bool:
    name = name.casefold()
    return name == "agentvault" or name.startswith("agentvault-")


def is_windows_elevated() -> bool:
    """Return ``True`` when the current Windows process holds an elevated token."""
    if sys.platform != "win32":
        return False
    try:
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return False
        return bool(windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def query_windows_task_logon_types(
    runner: Callable[[list[str]], Any],
    *,
    task_names: Sequence[str] = SUITE_WINDOWS_TASKS,
    task_prefixes: Sequence[str] = SUITE_WINDOWS_TASK_PREFIXES,
) -> list[TaskLogonObservation] | None:
    """Inspect installed suite Scheduled Tasks on Windows read-only.

    Enumerates tasks under ``\\`` with terminating error handling so access-denied
    or missing-cmdlet failures return ``None`` rather than looking like an empty
    healthy inventory, while genuinely absent tasks simply produce no match.
    """
    if not task_names and not task_prefixes:
        return []
    names_json = json.dumps(list(task_names))
    prefixes_json = json.dumps(list(task_prefixes))
    script = (
        "$ErrorActionPreference='Stop'; "
        f"$wanted = @(ConvertFrom-Json '{names_json}'); "
        f"$prefixes = @(ConvertFrom-Json '{prefixes_json}'); "
        "$all = @(Get-ScheduledTask -TaskPath '\\' -ErrorAction Stop); "
        "$out = @(); "
        "foreach ($t in $all) { "
        "  $n = [string]$t.TaskName; "
        "  $match = $wanted -contains $n; "
        "  if (-not $match) { "
        "    foreach ($p in $prefixes) { if ($n.StartsWith($p, [StringComparison]::OrdinalIgnoreCase)) { $match = $true; break } } "
        "  }; "
        "  if ($match) { "
        "    $out += [pscustomobject]@{ "
        "      name = $n; "
        "      logon_type = [string]$t.Principal.LogonType; "
        "      run_level = [string]$t.Principal.RunLevel; "
        "      state = [string]$t.State "
        "    } "
        "  } "
        "}; "
        "ConvertTo-Json -InputObject @($out) -Compress"
    )
    try:
        res = runner(
            ["powershell", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script]
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(res, "returncode", 1) != 0:
        return None
    stdout = (getattr(res, "stdout", "") or "").strip()
    if not stdout:
        return []
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    rows = parsed if isinstance(parsed, list) else [parsed]
    observations: list[TaskLogonObservation] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("name"):
            continue
        observations.append(
            TaskLogonObservation(
                name=str(row["name"]),
                logon_type=str(row.get("logon_type") or ""),
                state=str(row.get("state") or ""),
                run_level=str(row.get("run_level") or ""),
            )
        )
    return observations


def find_mismatched_tasks(
    observations: Sequence[TaskLogonObservation],
    desired_logon_type: str,
) -> list[TaskLogonObservation]:
    """Return tasks whose principal differs from their applicable policy."""
    expected = expected_principal_logon_type(desired_logon_type)
    return [
        obs for obs in observations
        if (
            (obs.logon_type, obs.run_level) != ("Interactive", "Limited")
            if is_vault_task(obs.name) else obs.logon_type != expected
        )
    ]
