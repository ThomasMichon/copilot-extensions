"""Idempotent Windows user-logon startup for ``install-footprint=new`` resident services.

Registers current-user ``HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run``
entries pointing at per-application headless startup scripts under
``<home>\\.copilot-extensions\\apps\\<app>\\logon.ps1`` for installed complete
resident services (``agent-dispatch``, locked ``agent-vault``, and
``agent-bridge``), and holds stale enabled legacy ``HKCU\\...\\Run`` entries
(such as ``HKCU\\...\\Run\\agent-dispatch`` pointing at
``<home>\\.agent-dispatch\\serve-service.ps1``) via ``StartupApproved\\Run`` and
the footprint-migration registration ledger so rollback restores them verbatim.

No elevation, no live service restarts, and no credential/unlock access occur
here: each ``logon.ps1`` fails closed when ``install-footprint`` is not ``new``,
when a migration fence/recovery hold or active maintenance notice is present, or
when the selected slot lacks a valid ``.install-complete.json``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from typing import Any
from uuid import uuid4

from . import application_footprints as footprints
from . import footprint_migration_registration_backends as backends
from . import footprint_migration_registrations as registrations_mod
from . import footprint_migration_state as states

RUN_VALUE_PREFIX = "copilot-extensions-"
LOGON_SCRIPT_NAME = "logon.ps1"
LOGON_CONFIG_NAME = "logon-config.json"
LOGON_SCRIPT_MARKER = "# copilot-extensions-new-footprint-logon: 1"
LOGON_CONFIG_SCHEMA = "copilot-extensions.windows-logon-startup"
_RUN_MAX_UTF16_UNITS = 260
_VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z._+-]*$")
_COMPLETE_RE = re.compile(
    r'^\{"version": "[^"\\]+", "completed_at": "[^"\\]+", "pid": (?:0|[1-9][0-9]*)(?:, "payload_hash": "[^"\\]+")?\}$'
)


@dataclass(frozen=True)
class ResidentServiceSpec:
    """Declarative Windows logon startup specification for one resident app."""

    app: str
    root_env: str
    module: str
    args: tuple[str, ...] = ("__source-start",)

    @property
    def run_name(self) -> str:
        return f"{RUN_VALUE_PREFIX}{self.app}"


RESIDENT_SERVICES: tuple[ResidentServiceSpec, ...] = (
    ResidentServiceSpec(
        app="agent-dispatch",
        root_env="AGENT_DISPATCH_INSTALL_DIR",
        module="agent_dispatch",
    ),
    ResidentServiceSpec(
        app="agent-vault",
        root_env="AGENT_VAULT_HOME",
        module="agent_vault",
    ),
    ResidentServiceSpec(
        app="agent-bridge",
        root_env="AGENT_BRIDGE_INSTALL_DIR",
        module="agent_bridge",
    ),
)

_MANAGED_APPS = frozenset(spec.app for spec in RESIDENT_SERVICES)


def _is_reparse_or_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return True
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _ordinary_dir(path: Path) -> bool:
    if not path.is_dir() or _is_reparse_or_link(path):
        return False
    return not any(_is_reparse_or_link(parent) for parent in path.parents)


def _read_selector_version(root: Path, name: str) -> str | None:
    marker = root / name
    if not marker.is_file() or _is_reparse_or_link(marker):
        return None
    try:
        value = marker.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        return None
    return value if _VERSION_RE.fullmatch(value) else None


def has_complete_slot(app_root: Path) -> bool:
    """True when ``app_root`` selects a physical, complete Windows application slot."""
    if not _ordinary_dir(app_root):
        return False
    for selector_name in ("current-version", "last-known-good"):
        version = _read_selector_version(app_root, selector_name)
        if version is None:
            continue
        slot = app_root / "versions" / version
        if not slot.is_dir() or _is_reparse_or_link(slot):
            continue
        venv_dir = slot / ".venv"
        if venv_dir.exists() and _is_reparse_or_link(venv_dir):
            continue
        complete_path = slot / ".install-complete.json"
        if not complete_path.is_file() or _is_reparse_or_link(complete_path):
            continue
        try:
            raw = complete_path.read_text(encoding="utf-8")
            if _COMPLETE_RE.fullmatch(raw) is None:
                continue
            parsed = json.loads(raw)
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(parsed, dict) or parsed.get("version") != version:
            continue
        for candidate in (venv_dir / "Scripts" / "python.exe", slot / "Scripts" / "python.exe"):
            if candidate.is_file() and not _is_reparse_or_link(candidate):
                return True
    return False


def _dispatch_scheduling_policy(app_root: Path) -> tuple[str, bool]:
    """Return ``(windows_scheduled_task, any_start_enabled)`` from ``installation.json``.

    Defaults match ``plugins/agent-dispatch/docs/windows-scheduling.md``:
    ``("preserve", True)`` when ``installation.json`` is absent.
    """
    policy_path = app_root / "installation.json"
    if not policy_path.is_file() or _is_reparse_or_link(policy_path):
        return "preserve", True
    try:
        info = policy_path.stat()
        if info.st_size > 65536:
            return "preserve", True
        doc = json.loads(policy_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return "preserve", True
    if not isinstance(doc, dict) or doc.get("version") != 1:
        return "preserve", True
    installation = doc.get("installation")
    if not isinstance(installation, dict):
        return "preserve", True
    local = installation.get("local")
    if not isinstance(local, dict):
        return "preserve", True
    mode = local.get("windows_scheduled_task", "preserve")
    if mode not in ("preserve", "enabled", "absent"):
        mode = "preserve"
    start_coord = local.get("start_coordinator", True) is not False
    start_sup = local.get("start_supervisor", True) is not False
    return mode, (start_coord or start_sup)


def _has_prior_dispatch_autostart(
    home: Path,
    backend: backends.WindowsBackend,
    held_ledger: dict[str, dict[str, Any]],
) -> bool:
    """True when an enabled or migration-held legacy Windows autostart exists for Dispatch.

    Unledgered manually-disabled legacy tasks/Run values are operator opt-outs
    and never count as consent to create an enabled replacement.
    """
    for entry in held_ledger.values():
        if isinstance(entry, dict):
            apps = entry.get("apps")
            if isinstance(apps, list) and "agent-dispatch" in apps:
                return True
    matcher = registrations_mod.Matcher(home, windows=True)
    for reg in backend._run_values():
        if not reg.enabled:
            continue
        match = matcher.match(reg.command)
        if match is not None and match.side == registrations_mod.LEGACY and "agent-dispatch" in match.apps:
            return True
    try:
        tasks = backend._tasks()
    except (OSError, backends.RegistrationError):
        return False
    for reg in tasks:
        if not reg.enabled:
            continue
        match = matcher.match(reg.command)
        if match is not None and match.side == registrations_mod.LEGACY and "agent-dispatch" in match.apps:
            return True
    return False


def _has_reparse_component(path: Path) -> bool:
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return True
        if stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400):
            return True
    return False


def _vault_configuration_root(options: Sequence[str]) -> str | None:
    """Extract a validated absolute ``--configuration-root`` path from restart options.

    Persists the explicit absolute path even if the directory is temporarily
    unavailable during reconciliation; ``logon.ps1`` suppresses Vault startup
    until the directory exists and is ordinary.
    """
    for index, token in enumerate(options):
        candidate: str | None = None
        if token == "--configuration-root" and index + 1 < len(options):
            candidate = options[index + 1]
        elif token.startswith("--configuration-root="):
            candidate = token.partition("=")[2]
        if candidate is None:
            continue
        if not candidate or any(ch in candidate for ch in ("\r", "\n", "\0")):
            return None
        path = Path(candidate)
        if not path.is_absolute() or ".." in path.parts or _has_reparse_component(path):
            return None
        if path.exists() and not path.is_dir():
            return None
        return str(path)
    return None


def _persisted_vault_options(home: Path) -> tuple[str, ...]:
    """Recover persisted Vault startup options from applied/owed migration journals."""
    try:
        applied = states.latest_applied(home)
    except (OSError, ValueError):
        applied = None
    if isinstance(applied, dict):
        raw = applied.get("restartOptions")
        if isinstance(raw, dict):
            opts = raw.get("agent-vault")
            if isinstance(opts, list) and all(isinstance(item, str) for item in opts):
                return tuple(opts)
    try:
        owed = states.owed_start_options(home, forward=True, current="").get("agent-vault")
    except (OSError, ValueError):
        owed = None
    return tuple(owed) if owed else ()


def render_logon_script(spec: ResidentServiceSpec) -> str:
    """Render the self-checking, fail-closed PowerShell logon launcher for ``spec``."""
    args_literal = ", ".join(f"'{arg}'" for arg in spec.args)
    if spec.app == "agent-vault":
        vault_opts_block = (
            "$cfgPath = Join-Path $appRoot 'logon-config.json'\n"
            "$prefixArgs = @()\n"
            "if (Test-Path -LiteralPath $cfgPath) {\n"
            "    try {\n"
            "        $cfgItem = Get-Item -LiteralPath $cfgPath -Force -ErrorAction Stop\n"
            "        if ($cfgItem.PSIsContainer -or ($cfgItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $cfgItem.Length -gt 4096) { exit 0 }\n"
            "        $cfgDoc = [IO.File]::ReadAllText($cfgItem.FullName) | ConvertFrom-Json -ErrorAction Stop\n"
            f"        if (-not ($cfgDoc -is [pscustomobject]) -or [string]$cfgDoc.schema -cne '{LOGON_CONFIG_SCHEMA}' -or $cfgDoc.version -ne 1 -or -not ($cfgDoc.configuration_root -is [string]) -or -not $cfgDoc.configuration_root) {{ exit 0 }}\n"
            "        $cfgRoot = [string]$cfgDoc.configuration_root\n"
            "        if (-not [IO.Path]::IsPathRooted($cfgRoot) -or -not (Test-OrdinaryPath $cfgRoot -Directory)) { exit 0 }\n"
            "        $prefixArgs = @('--configuration-root', $cfgRoot)\n"
            "    } catch { exit 0 }\n"
            "}\n"
        )
    else:
        vault_opts_block = "$prefixArgs = @()\n"

    if spec.app == "agent-dispatch":
        admission_block = (
            "$instPolicyPath = Join-Path $appRoot 'installation.json'\n"
            "if (Test-Path -LiteralPath $instPolicyPath) {\n"
            "    try {\n"
            "        if (-not (Test-OrdinaryPath $instPolicyPath)) { exit 0 }\n"
            "        $instItem = Get-Item -LiteralPath $instPolicyPath -Force -ErrorAction Stop\n"
            "        if ($instItem.Length -gt 65536) { exit 0 }\n"
            "        $instDoc = [IO.File]::ReadAllText($instItem.FullName) | ConvertFrom-Json -ErrorAction Stop\n"
            "        $instLocal = if ($instDoc -is [pscustomobject] -and $instDoc.installation -is [pscustomobject]) { $instDoc.installation.local } else { $null }\n"
            "        if ($instLocal -is [pscustomobject]) {\n"
            "            if ([string]$instLocal.windows_scheduled_task -ceq 'absent') { exit 0 }\n"
            "            if ($instLocal.start_coordinator -eq $false -and $instLocal.start_supervisor -eq $false) { exit 0 }\n"
            "        }\n"
            "    } catch { exit 0 }\n"
            "}\n"
            "& $python -I -B -X utf8 -c \"from agent_dispatch.action_controls import action_decision; "
            "d = action_decision('automatic-runtime-reconcile', automatic=True); "
            "raise SystemExit(3 if d.inhibited or d.error else 0)\"\n"
            "if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
        )
    else:
        admission_block = ""

    return (
        f"{LOGON_SCRIPT_MARKER}\n"
        "$ErrorActionPreference = 'Stop'\n"
        "function Test-OrdinaryPath {\n"
        "    param([Parameter(Mandatory)][string]$Path, [switch]$Directory)\n"
        "    try {\n"
        "        $full = [IO.Path]::GetFullPath($Path)\n"
        "        $item = Get-Item -LiteralPath $full -Force -ErrorAction Stop\n"
        "        if ($Directory) { if (-not $item.PSIsContainer) { return $false } } else { if ($item.PSIsContainer) { return $false } }\n"
        "        $cur = $full\n"
        "        while ($cur) {\n"
        "            $attr = [IO.File]::GetAttributes($cur)\n"
        "            if ($attr -band [IO.FileAttributes]::ReparsePoint) { return $false }\n"
        "            $parent = [IO.Path]::GetDirectoryName($cur)\n"
        "            if (-not $parent -or $parent -ceq $cur) { break }\n"
        "            $cur = $parent\n"
        "        }\n"
        "        return $true\n"
        "    } catch { return $false }\n"
        "}\n"
        "\n"
        "$appRoot = $PSScriptRoot\n"
        "if (-not (Test-OrdinaryPath $appRoot -Directory)) { exit 0 }\n"
        "$appsDir = Split-Path -Parent $appRoot\n"
        "$suite = Split-Path -Parent $appsDir\n"
        "if ((Split-Path -Leaf $appsDir) -cne 'apps' -or (Split-Path -Leaf $suite) -cne '.copilot-extensions') { exit 0 }\n"
        "\n"
        "# 1. Fail closed unless install-footprint is strictly 'new' (also blocks unresolved recovery).\n"
        "$selPath = Join-Path $suite 'install-footprint'\n"
        "if (-not (Test-OrdinaryPath $selPath)) { exit 0 }\n"
        "try {\n"
        "    $selItem = Get-Item -LiteralPath $selPath -Force -ErrorAction Stop\n"
        "    if ($selItem.Length -gt 64) { exit 0 }\n"
        "    $selRaw = [IO.File]::ReadAllText($selItem.FullName)\n"
        "} catch { exit 0 }\n"
        "if ($selRaw -cne 'new' -and $selRaw -cne \"new`n\" -and $selRaw -cne \"new`r`n\") { exit 0 }\n"
        "\n"
        "# 2. Respect active footprint-migration copy-window fences.\n"
        "$migDir = Join-Path $suite 'footprint-migration'\n"
        "$fencePath = Join-Path $migDir 'fence'\n"
        "if ([IO.File]::Exists($fencePath)) {\n"
        "    try {\n"
        "        $parts = [IO.File]::ReadAllText($fencePath).Split([char[]]\" `t`r`n\", [StringSplitOptions]::RemoveEmptyEntries)\n"
        "        if ($parts.Count -ne 3 -or $parts[0] -cnotmatch '^\\d+$' -or $parts[1] -cnotmatch '^\\d+$') { exit 0 }\n"
        "        if ([DateTimeOffset]::UtcNow.ToUnixTimeSeconds() -lt [long]$parts[1] -and (Get-Process -Id ([int]$parts[0]) -ErrorAction SilentlyContinue)) { exit 0 }\n"
        "    } catch { exit 0 }\n"
        "}\n"
        "\n"
        "# 3. Respect canonical enter_maintenance() marker/sidecar and active maintenance notices.\n"
        "if (Test-Path -LiteralPath (Join-Path $suite 'maintenance')) { exit 0 }\n"
        "$maintPath = Join-Path $suite 'maintenance.json'\n"
        "if ([IO.File]::Exists($maintPath)) {\n"
        "    try {\n"
        "        $maint = [IO.File]::ReadAllText($maintPath) | ConvertFrom-Json -ErrorAction Stop\n"
        "        if ($maint -is [pscustomobject] -and $maint.version -eq 1 -and ([string]$maint.status -ceq 'active' -or [string]$maint.schema -ceq 'copilot-extensions.installation-maintenance')) { exit 0 }\n"
        "    } catch { exit 0 }\n"
        "}\n"
        "\n"
        "# 4. Resolve a complete, non-reparse selected slot, completion marker, and interpreter.\n"
        "$python = $null\n"
        "foreach ($selName in @('current-version', 'last-known-good')) {\n"
        "    $mPath = Join-Path $appRoot $selName\n"
        "    if (-not (Test-OrdinaryPath $mPath)) { continue }\n"
        "    try { $ver = [IO.File]::ReadAllText($mPath).Trim() } catch { continue }\n"
        "    if (-not $ver -or $ver -cnotmatch '^[0-9][0-9A-Za-z._+-]*$') { continue }\n"
        "    $slot = Join-Path (Join-Path $appRoot 'versions') $ver\n"
        "    if (-not (Test-OrdinaryPath $slot -Directory)) { continue }\n"
        "    $completePath = Join-Path $slot '.install-complete.json'\n"
        "    if (-not (Test-OrdinaryPath $completePath)) { continue }\n"
        "    try {\n"
        "        $rawComplete = [IO.File]::ReadAllText($completePath)\n"
        "        if ($rawComplete -cnotmatch '^\\{\"version\": \"[^\"\\\\]+\", \"completed_at\": \"[^\"\\\\]+\", \"pid\": (0|[1-9][0-9]*)(, \"payload_hash\": \"[^\"\\\\]+\")?\\}$') { continue }\n"
        "        $completeDoc = $rawComplete | ConvertFrom-Json -ErrorAction Stop\n"
        "        if (-not ($completeDoc -is [pscustomobject]) -or [string]$completeDoc.version -cne $ver) { continue }\n"
        "    } catch { continue }\n"
        "    foreach ($rel in @('.venv\\Scripts\\python.exe', 'Scripts\\python.exe')) {\n"
        "        $cand = Join-Path $slot $rel\n"
        "        if (Test-OrdinaryPath $cand) { $python = $cand; break }\n"
        "    }\n"
        "    if ($python) { break }\n"
        "}\n"
        "if (-not $python) { exit 0 }\n"
        "\n"
        "Remove-Item Env:PYTHONHOME, Env:PYTHONPATH, Env:VIRTUAL_ENV, Env:UV_PROJECT, Env:UV_PROJECT_ENVIRONMENT, Env:__PYVENV_LAUNCHER__ -ErrorAction SilentlyContinue\n"
        f"[Environment]::SetEnvironmentVariable('{spec.root_env}', $appRoot)\n"
        "$env:AGENT_RT_ROOT = $appRoot\n"
        "$env:PYTHONUTF8 = '1'\n"
        f"{vault_opts_block}"
        f"{admission_block}"
        f"$cmdArgs = @('-I', '-B', '-X', 'utf8', '-m', '{spec.module}') + $prefixArgs + @({args_literal})\n"
        "& $python @cmdArgs\n"
        "exit $LASTEXITCODE\n"
    )


def run_command(script_path: Path) -> str:
    """Build the headless HKCU Run command string naming ``script_path``."""
    raw = str(script_path)
    if any(ch in raw for ch in ("\r", "\n", "\0", '"')):
        raise ValueError(f"unsupported logon startup script path: {raw!r}")
    command = (
        "conhost.exe --headless powershell.exe -NoProfile -ExecutionPolicy Bypass "
        f'-WindowStyle Hidden -File "{raw}"'
    )
    units = len(command.encode("utf-16-le")) // 2
    if units > _RUN_MAX_UTF16_UNITS:
        raise ValueError(
            f"Windows Run command for {script_path.parent.name} is {units} UTF-16 code units; "
            f"maximum is {_RUN_MAX_UTF16_UNITS}"
        )
    return command


def _write_atomic_text(path: Path, text: str) -> bool:
    """Atomically write ``text`` to ``path`` when changed; return True if updated."""
    if path.exists() and _is_reparse_or_link(path):
        raise ValueError(f"refusing to write linked logon startup file: {path}")
    encoded = text.encode("utf-8")
    if path.is_file():
        try:
            if path.read_bytes() == encoded:
                return False
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=f".{uuid4().hex}.tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return True


def _write_vault_logon_config(app_root: Path, configuration_root: str) -> bool:
    payload = json.dumps(
        {
            "schema": LOGON_CONFIG_SCHEMA,
            "version": 1,
            "configuration_root": configuration_root,
        },
        indent=2,
        sort_keys=True,
    ) + "\n"
    return _write_atomic_text(app_root / LOGON_CONFIG_NAME, payload)


def _read_run_values(registry: Any) -> dict[str, object]:
    try:
        key = registry.OpenKey(registry.HKEY_CURRENT_USER, backends.RUN_KEY, 0, registry.KEY_READ)
    except FileNotFoundError:
        return {}
    values: dict[str, object] = {}
    with key:
        index = 0
        while True:
            try:
                name, data, _kind = registry.EnumValue(key, index)
            except OSError:
                break
            values[name] = data
            index += 1
    return values


def _write_run_value(registry: Any, name: str, command: str) -> None:
    reg_sz = getattr(registry, "REG_SZ", 1)
    with registry.CreateKeyEx(
        registry.HKEY_CURRENT_USER, backends.RUN_KEY, 0, registry.KEY_SET_VALUE,
    ) as key:
        registry.SetValueEx(key, name, 0, reg_sz, command)


def _delete_run_value(registry: Any, name: str) -> None:
    for key_path in (backends.RUN_KEY, backends.APPROVED_KEY):
        try:
            with registry.OpenKey(
                registry.HKEY_CURRENT_USER, key_path, 0, registry.KEY_SET_VALUE,
            ) as key:
                registry.DeleteValue(key, name)
        except FileNotFoundError:
            pass


def _is_owned_script_command(command: object, expected_cmd: str) -> bool:
    """True only when ``command`` equals the canonical managed Run command (ignoring slash/case)."""
    if not isinstance(command, str):
        return False
    return command.replace("/", "\\").casefold() == expected_cmd.replace("/", "\\").casefold()


def _unledgered_legacy_disabled_apps(
    home: Path,
    backend: backends.WindowsBackend,
    held_ledger: dict[str, dict[str, Any]],
) -> set[str]:
    """Return managed apps whose legacy HKCU Run entry was disabled outside the migration ledger."""
    matcher = registrations_mod.Matcher(home, windows=True)
    manually_disabled: set[str] = set()
    active_or_held: set[str] = set()
    for reg in backend._run_values():
        match = matcher.match(reg.command)
        if match is None or match.side != registrations_mod.LEGACY:
            continue
        for app in match.apps:
            if app not in _MANAGED_APPS:
                continue
            if reg.enabled or reg.key in held_ledger:
                active_or_held.add(app)
            else:
                manually_disabled.add(app)
    return manually_disabled - active_or_held


def _hold_stale_legacy_run_values(
    home: Path,
    backend: backends.WindowsBackend,
    migration_id: str,
) -> list[str]:
    """Disable enabled legacy HKCU Run entries for managed services via StartupApproved + ledger.

    Preserves the legacy Run value's exact command string and records/refreshes its
    current command and ``StartupApproved\\Run`` state in
    ``footprint-migration/registrations.json`` with ``restoreOn: "legacy"`` so
    ``footprint migrate --rollback`` restores it cleanly even if it was rewritten
    and re-enabled after an earlier hold. Never touches SSH carriers or foreign
    Run entries.
    """
    matcher = registrations_mod.Matcher(home, windows=True)
    held_ledger = registrations_mod.read_ledger(home)
    held_now: list[str] = []
    for reg in backend._run_values():
        if not reg.enabled:
            continue
        match = matcher.match(reg.command)
        if match is None or match.side != registrations_mod.LEGACY:
            continue
        if not any(app in _MANAGED_APPS for app in match.apps):
            continue
        restore = backend.capture(reg)
        held_ledger[reg.key] = {
            "kind": reg.kind,
            "name": reg.name,
            "command": reg.command,
            "apps": list(match.apps),
            "side": match.side,
            "restoreOn": registrations_mod.LEGACY,
            "restore": restore,
            "heldBy": migration_id,
            "heldAt": "reconcile",
        }
        registrations_mod._write_ledger(home, held_ledger)
        backend.disable(reg, restore)
        held_now.append(reg.key)
    return held_now


def reconcile(
    home: Path,
    *,
    backend: backends.WindowsBackend | None = None,
    migration_id: str = "windows-logon-reconcile",
    vault_options: Sequence[str] = (),
    enforce_length_limit: bool = True,
) -> dict[str, Any]:
    """Idempotently reconcile Windows new-footprint user-logon startup entries.

    Only acts when ``install-footprint`` is strictly ``new``. Does not require
    elevation, does not restart or signal any running daemon, and never accesses
    Vault credentials.
    """
    selector = footprints.install_footprint(home)
    if selector != "new":
        return {
            "status": "skipped",
            "reason": f"install-footprint={selector}",
            "registered": [],
            "unchanged": [],
            "heldLegacyRun": [],
            "skipped": [],
            "errors": [],
        }

    if backend is None:
        if sys.platform != "win32":
            return {
                "status": "skipped",
                "reason": "non-windows",
                "registered": [],
                "unchanged": [],
                "heldLegacyRun": [],
                "skipped": [],
                "errors": [],
            }
        backend = backends.WindowsBackend()

    registry = backend.registry
    apps_root = states.suite_root(home) / "apps"
    existing_run = _read_run_values(registry)
    existing_by_fold: dict[str, tuple[str, object]] = {
        name.casefold(): (name, value) for name, value in existing_run.items()
    }
    registered: list[str] = []
    unchanged: list[str] = []
    retired: list[str] = []
    skipped: list[dict[str, str]] = []
    errors: list[str] = []

    effective_vault_options = tuple(vault_options) if vault_options else _persisted_vault_options(home)
    vault_config_root = _vault_configuration_root(effective_vault_options)
    initial_ledger = registrations_mod.read_ledger(home)
    legacy_operator_disabled = _unledgered_legacy_disabled_apps(home, backend, initial_ledger)

    for spec in RESIDENT_SERVICES:
        app_root = apps_root / spec.app
        if not has_complete_slot(app_root):
            skipped.append({"app": spec.app, "reason": "no-complete-slot"})
            continue
        script_path = app_root / LOGON_SCRIPT_NAME
        try:
            if enforce_length_limit:
                expected_cmd = run_command(script_path)
            else:
                expected_cmd = (
                    "conhost.exe --headless powershell.exe -NoProfile -ExecutionPolicy Bypass "
                    f'-WindowStyle Hidden -File "{script_path}"'
                )
        except ValueError as error:
            errors.append(f"{spec.app}: {error}")
            continue

        matched_entry = existing_by_fold.get(spec.run_name.casefold())
        existing_name = matched_entry[0] if matched_entry is not None else spec.run_name
        current_val = matched_entry[1] if matched_entry is not None else None
        if spec.app == "agent-dispatch":
            sched_mode, start_enabled = _dispatch_scheduling_policy(app_root)
            if not start_enabled or sched_mode == "absent":
                if current_val is not None and _is_owned_script_command(current_val, expected_cmd):
                    try:
                        _delete_run_value(registry, existing_name)
                        existing_by_fold.pop(spec.run_name.casefold(), None)
                        retired.append(spec.app)
                    except OSError as error:
                        errors.append(f"{spec.app}: {type(error).__name__}: {error}")
                skipped.append({"app": spec.app, "reason": "opted-out-by-installation-policy"})
                continue
            if (
                sched_mode == "preserve"
                and current_val is None
                and not _has_prior_dispatch_autostart(home, backend, initial_ledger)
            ):
                skipped.append({"app": spec.app, "reason": "no-prior-autostart-consent"})
                continue

        if current_val is not None and not _is_owned_script_command(current_val, expected_cmd):
            skipped.append({"app": spec.app, "reason": "foreign-run-value"})
            continue

        try:
            script_changed = _write_atomic_text(script_path, render_logon_script(spec))
            config_changed = False
            if spec.app == "agent-vault" and vault_config_root is not None:
                config_changed = _write_vault_logon_config(app_root, vault_config_root)
            run_changed = current_val != expected_cmd
            if run_changed:
                _write_run_value(registry, existing_name, expected_cmd)
                existing_by_fold[spec.run_name.casefold()] = (existing_name, expected_cmd)
                if current_val is None and spec.app in legacy_operator_disabled:
                    # Carry forward an unledgered operator Task Manager disable of the legacy entry.
                    backend.disable(
                        backends.Registration(backends.RUN_VALUE, existing_name, expected_cmd, enabled=True),
                        {},
                    )
            # Re-enable if a prior rollback held this exact new-footprint entry in the ledger;
            # never override a manual Task Manager disable that has no ledger entry.
            reenabled = False
            reg_key = f"{backends.RUN_VALUE}:{existing_name}"
            held_ledger = registrations_mod.read_ledger(home)
            entry = held_ledger.get(reg_key)
            if (
                isinstance(entry, dict)
                and entry.get("restoreOn") == registrations_mod.NEW
                and _is_owned_script_command(entry.get("command"), expected_cmd)
            ):
                backend.enable(
                    backends.Registration(backends.RUN_VALUE, existing_name, expected_cmd, enabled=False),
                    entry.get("restore") or {},
                )
                held_ledger.pop(reg_key, None)
                registrations_mod._write_ledger(home, held_ledger)
                reenabled = True
            if script_changed or config_changed or run_changed or reenabled:
                registered.append(spec.app)
            else:
                unchanged.append(spec.app)
        except (OSError, ValueError, backends.RegistrationError) as error:
            errors.append(f"{spec.app}: {type(error).__name__}: {error}")

    held_legacy: list[str] = []
    try:
        held_legacy = _hold_stale_legacy_run_values(home, backend, migration_id)
    except (OSError, ValueError, backends.RegistrationError) as error:
        errors.append(f"legacy-run-hold: {type(error).__name__}: {error}")

    return {
        "status": "error" if errors else "ok",
        "registered": registered,
        "unchanged": unchanged,
        "retired": retired,
        "heldLegacyRun": held_legacy,
        "skipped": skipped,
        "errors": errors,
    }
