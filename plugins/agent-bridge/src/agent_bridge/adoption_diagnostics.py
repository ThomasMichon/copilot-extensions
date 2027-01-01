"""Read-only relaunch-selection and adoption diagnostics for ``agent-bridge``.

Separates three distinct evidence planes without mutating host state, forcing
daemon activation, or marking a valid installation failed solely because an
earlier predecessor generation still serves:

1. ``relaunch_selection`` — installed selected slot, install-success receipt,
   and (on Windows ``install-footprint=new``) the authoritative current-user
   ``HKCU\\...\\Run\\copilot-extensions-agent-bridge`` launcher registration.
2. ``live_serving`` — the observed live serving daemon (or inactive/forwarded
   route, or ``unknown`` when observation fails).
3. ``adoption`` — whether live serving is ``current``, ``deferred`` (valid
   incoming slot selected while a verified predecessor still serves),
   ``inactive``, ``forwarded``, or ``unknown``.
"""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any

from .install_paths import (
    INSTALL_DIR_ENV,
    install_dir,
    uses_application_install_dir,
)

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
_BRIDGE_RUN_NAME = "copilot-extensions-agent-bridge"
_CANONICAL_WINDOWS_BRIDGE_LOGON_SCRIPT = (
    "# copilot-extensions-new-footprint-logon: 1\n"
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
    "[Environment]::SetEnvironmentVariable('AGENT_BRIDGE_INSTALL_DIR', $appRoot)\n"
    "$env:AGENT_RT_ROOT = $appRoot\n"
    "$env:PYTHONUTF8 = '1'\n"
    "$prefixArgs = @()\n"
    "$cmdArgs = @('-I', '-B', '-X', 'utf8', '-m', 'agent_bridge') + $prefixArgs + @('__source-start')\n"
    "& $python @cmdArgs\n"
    "exit $LASTEXITCODE\n"
)
_CANONICAL_WINDOWS_BRIDGE_LOGON_BYTES = _CANONICAL_WINDOWS_BRIDGE_LOGON_SCRIPT.encode("utf-8")
_VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z._+-]*$")
_COMPLETE_RE = re.compile(
    r'^\{"version": "[^"\\]+", "completed_at": "[^"\\]+", "pid": (?:0|[1-9][0-9]*)(?:, "payload_hash": "[^"\\]+")?\}$'
)
_ERROR_NO_MORE_ITEMS = 259
_REG_SZ_KINDS = frozenset({1, 2})
_REG_BINARY_KIND = 3
_STARTUP_APPROVED_LEN = 12
_ENABLED_FIRST_BYTES = frozenset({0x02, 0x06})
_DISABLED_FIRST_BYTES = frozenset({0x03, 0x07})
_MAX_SCRIPT_BYTES = 64 * 1024
_MAX_RECEIPT_BYTES = 16 * 1024
_RUN_MAX_UTF16_UNITS = 260
_WINDOWS_CONVERGENCE_CMD = (
    "worktree-manager footprint convergence --inspect-windows-autostart --json"
)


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


def _is_ordinary_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and not _has_reparse_component(path)


def _is_ordinary_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not _has_reparse_component(path)


def _read_selector(root: Path, filename: str) -> str | None:
    path = root / filename
    if not _is_ordinary_file(path):
        return None
    try:
        value = path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        return None
    return value if _VERSION_RE.fullmatch(value) else None


def _resolve_slot_dir(root: Path, version: str, *, allow_short_slot: bool = True) -> Path | None:
    versions = root / "versions"
    if allow_short_slot:
        try:
            from ._installation_slot_binding import find_short_runtime_slot

            short = find_short_runtime_slot(versions, version)
        except (OSError, ValueError):
            return None
        except ImportError:
            short = None
        if short is not None:
            return short
    return versions / version


def _inspect_slot(
    root: Path, version: str | None, *, platform_name: str, allow_short_slot: bool = True,
) -> dict[str, Any]:
    if version is None:
        return {
            "version": None,
            "complete": False,
            "interpreter_present": False,
            "install_success_present": False,
            "install_success_matches": False,
        }
    slot = _resolve_slot_dir(root, version, allow_short_slot=allow_short_slot)
    if slot is None or not _is_ordinary_dir(slot):
        return {
            "version": version,
            "complete": False,
            "interpreter_present": False,
            "install_success_present": False,
            "install_success_matches": False,
        }
    complete_path = slot / ".install-complete.json"
    complete = False
    if _is_ordinary_file(complete_path):
        try:
            raw = complete_path.read_text(encoding="utf-8")
            if _COMPLETE_RE.fullmatch(raw) is not None:
                parsed = json.loads(raw)
                complete = isinstance(parsed, dict) and parsed.get("version") == version
        except (OSError, UnicodeError, ValueError):
            complete = False
    rel_py = ("Scripts", "python.exe") if platform_name == "win32" else ("bin", "python")
    if platform_name == "win32":
        interpreter_present = any(
            _is_ordinary_file(candidate)
            for candidate in (slot.joinpath(".venv", *rel_py), slot.joinpath(*rel_py))
        )
    else:
        # POSIX uv venvs commonly place `.venv/bin/python` as a symlink to the
        # base interpreter; match `daemon_skew._slot_is_usable()` on POSIX.
        interpreter_present = any(
            candidate.is_file()
            for candidate in (slot.joinpath(".venv", *rel_py), slot.joinpath(*rel_py))
        )
    receipt_path = slot / "install-success.json"
    receipt_present = os.path.lexists(receipt_path)
    receipt_matches = False
    if _is_ordinary_file(receipt_path):
        try:
            if receipt_path.stat().st_size <= _MAX_RECEIPT_BYTES:
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                receipt_matches = (
                    isinstance(receipt, dict)
                    and receipt.get("state") == "installed"
                    and receipt.get("version") == version
                )
        except (OSError, UnicodeError, ValueError):
            receipt_matches = False
    return {
        "version": version,
        "complete": complete,
        "interpreter_present": interpreter_present,
        "install_success_present": receipt_present,
        "install_success_matches": receipt_matches,
    }


def _read_registry_map(
    registry: Any, subkey: str,
) -> tuple[dict[str, tuple[str, object, int]] | None, str | None]:
    try:
        key = registry.OpenKey(registry.HKEY_CURRENT_USER, subkey, 0, registry.KEY_READ)
    except FileNotFoundError:
        return {}, None
    except OSError as error:
        if getattr(error, "winerror", None) == 2:
            return {}, None
        return None, f"{type(error).__name__}: {error}"
    values: dict[str, tuple[str, object, int]] = {}
    with key:
        index = 0
        while True:
            try:
                name, data, kind = registry.EnumValue(key, index)
            except OSError as error:
                winerror = getattr(error, "winerror", None)
                if winerror == _ERROR_NO_MORE_ITEMS or (
                    not isinstance(error, PermissionError)
                    and winerror is None
                    and "no more" in str(error).lower()
                ):
                    break
                return None, f"{type(error).__name__}: {error}"
            if isinstance(name, str):
                values[name.casefold()] = (name, data, int(kind))
            index += 1
    return values, None


def _classify_approval(
    approvals: dict[str, tuple[str, object, int]] | None,
    approvals_error: str | None,
    run_name: str,
) -> tuple[str, bool | None]:
    if approvals_error is not None or approvals is None:
        return "unreadable", None
    entry = approvals.get(run_name.casefold())
    if entry is None:
        return "default-enabled", True
    _orig_name, data, kind = entry
    if kind != _REG_BINARY_KIND or not isinstance(data, (bytes, bytearray)):
        return "malformed", None
    raw = bytes(data)
    if len(raw) != _STARTUP_APPROVED_LEN:
        return "malformed", None
    if raw[0] in _ENABLED_FIRST_BYTES:
        return "enabled", True
    if raw[0] in _DISABLED_FIRST_BYTES:
        return "disabled", False
    return "malformed", None


def _read_footprint_selector(suite_root: Path) -> str:
    selector_path = suite_root / "install-footprint"
    if not os.path.lexists(selector_path):
        return "absent"
    if not _is_ordinary_file(selector_path):
        return "non-ordinary"
    try:
        if selector_path.stat().st_size > 64:
            return "invalid"
        raw = selector_path.read_bytes()
    except OSError:
        return "unreadable"
    if raw in (b"new", b"new\n", b"new\r\n"):
        return "new"
    if raw in (b"legacy", b"legacy\n", b"legacy\r\n"):
        return "legacy"
    return "invalid"


def _expected_windows_run_command(script_path: Path) -> str:
    return (
        "conhost.exe --headless powershell.exe -NoProfile -ExecutionPolicy Bypass "
        f'-WindowStyle Hidden -File "{script_path}"'
    )


def _inspect_windows_new_footprint_launcher(
    root: Path, *, registry: Any = None, enforce_length_limit: bool = True,
) -> dict[str, Any]:
    """Fast, zero-subprocess inspection of the authoritative Windows HKCU Run launcher."""
    suite_root = root.parent.parent
    footprint_selector = _read_footprint_selector(suite_root)
    script_path = root / "logon.ps1"
    script_state = "missing"
    if os.path.lexists(script_path):
        if not _is_ordinary_file(script_path):
            script_state = "non-ordinary-or-reparse"
        else:
            try:
                if script_path.stat().st_size > _MAX_SCRIPT_BYTES:
                    script_state = "oversized"
                else:
                    actual = script_path.read_bytes()
                    script_state = (
                        "matches-canonical"
                        if actual == _CANONICAL_WINDOWS_BRIDGE_LOGON_BYTES
                        else "content-mismatch"
                    )
            except OSError:
                script_state = "unreadable"

    reg_mod = registry
    if reg_mod is None:
        try:
            reg_mod = importlib.import_module("winreg")
        except ImportError:
            reg_mod = None
    if reg_mod is None:
        return {
            "kind": "run-value",
            "registry_key": f"HKCU\\{_RUN_KEY}",
            "value_name": _BRIDGE_RUN_NAME,
            "footprint_selector": footprint_selector,
            "present": None,
            "matches_expected_command": None,
            "approval_state": "unavailable",
            "enabled": None,
            "script_path": str(script_path),
            "script_state": script_state,
            "verification_scope": "slot-only",
            "task_scheduler_inspected": False,
            "legacy_task_policy": "superseded-when-disabled",
            "full_verification_command": _WINDOWS_CONVERGENCE_CMD,
        }

    run_map, run_err = _read_registry_map(reg_mod, _RUN_KEY)
    approval_map, approval_err = _read_registry_map(reg_mod, _APPROVED_KEY)
    if run_err is not None or run_map is None:
        return {
            "kind": "run-value",
            "registry_key": f"HKCU\\{_RUN_KEY}",
            "value_name": _BRIDGE_RUN_NAME,
            "footprint_selector": footprint_selector,
            "present": None,
            "matches_expected_command": None,
            "approval_state": "unreadable",
            "enabled": None,
            "script_path": str(script_path),
            "script_state": script_state,
            "verification_scope": "registry-unreadable",
            "task_scheduler_inspected": False,
            "legacy_task_policy": "superseded-when-disabled",
            "full_verification_command": _WINDOWS_CONVERGENCE_CMD,
        }

    expected_cmd = _expected_windows_run_command(script_path)
    utf16_units = len(expected_cmd.encode("utf-16-le")) // 2
    command_too_long = enforce_length_limit and utf16_units > _RUN_MAX_UTF16_UNITS
    entry = run_map.get(_BRIDGE_RUN_NAME.casefold())
    present = entry is not None
    value_name = entry[0] if entry is not None else _BRIDGE_RUN_NAME
    matches = (
        not command_too_long
        and entry is not None
        and entry[2] in _REG_SZ_KINDS
        and isinstance(entry[1], str)
        and entry[1].replace("/", "\\").casefold() == expected_cmd.replace("/", "\\").casefold()
    )
    approval_state, enabled = (
        _classify_approval(approval_map, approval_err, value_name)
        if present
        else ("absent", None)
    )
    return {
        "kind": "run-value",
        "registry_key": f"HKCU\\{_RUN_KEY}",
        "value_name": value_name,
        "footprint_selector": footprint_selector,
        "present": present,
        "matches_expected_command": matches,
        **({"command_length_exceeded": True} if command_too_long else {}),
        "approval_state": approval_state,
        "enabled": enabled,
        "script_path": str(script_path),
        "script_state": script_state,
        "verification_scope": "registry-and-slot",
        "task_scheduler_inspected": False,
        "legacy_task_policy": "superseded-when-disabled",
        "full_verification_command": _WINDOWS_CONVERGENCE_CMD,
    }


def _resolve_inspection_root(install_root: Path | None) -> Path | None:
    if install_root is not None:
        return install_root
    try:
        root = install_dir()
    except Exception:
        return None
    if os.environ.get(INSTALL_DIR_ENV) or os.environ.get("AGENT_BRIDGE_HOME"):
        return root
    try:
        versions_root = (root / "versions").resolve()
        if Path(sys.prefix).resolve().is_relative_to(versions_root):
            return root
    except OSError:
        return None
    return None


def inspect_relaunch_selection(
    install_root: Path | None = None,
    *,
    is_local: bool = True,
    platform_name: str | None = None,
    registry: Any = None,
    enforce_length_limit: bool = True,
) -> dict[str, Any]:
    """Read-only observation of installed slot selection and registered launcher."""
    if not is_local:
        return {
            "status": "not-applicable",
            "install_valid": None,
            "selected_version": None,
            "effective_selector": None,
            "slot": None,
            "launcher": None,
        }
    plat = platform_name or sys.platform
    root = _resolve_inspection_root(install_root)
    if root is None or not _is_ordinary_dir(root):
        return {
            "status": "unavailable",
            "install_valid": None,
            "selected_version": None,
            "effective_selector": None,
            "slot": None,
            "launcher": None,
        }

    is_app_footprint = uses_application_install_dir(root)
    # Windows app-footprint logon.ps1 only resolves versions/<selected-version>,
    # never short slots (~s-<hash>); inspect the exact physical path it uses.
    allow_short = not (plat == "win32" and is_app_footprint)
    current_ver = _read_selector(root, "current-version")
    lkg_ver = _read_selector(root, "last-known-good")
    current_slot = _inspect_slot(
        root, current_ver, platform_name=plat, allow_short_slot=allow_short,
    )
    lkg_slot = _inspect_slot(
        root, lkg_ver, platform_name=plat, allow_short_slot=allow_short,
    )
    current_usable = current_slot["complete"] and current_slot["interpreter_present"]
    lkg_usable = lkg_slot["complete"] and lkg_slot["interpreter_present"]

    if current_usable:
        effective_selector: str | None = "current-version"
        selected_version = current_ver
        slot_summary = current_slot
        slot_valid = True
    elif lkg_usable:
        effective_selector = "last-known-good"
        selected_version = lkg_ver
        slot_summary = lkg_slot
        # Application-footprint launch uses __source-start (_check_selection), which
        # strictly requires current-version; legacy ordinary startup admits LKG.
        slot_valid = (current_ver == lkg_ver) if is_app_footprint else True
    else:
        effective_selector = None
        selected_version = current_ver or lkg_ver
        slot_summary = current_slot if current_ver else lkg_slot
        slot_valid = False

    launcher: dict[str, Any] | None = None
    receipt_required_ok = (
        bool(slot_summary["install_success_matches"]) if is_app_footprint else True
    )
    if plat == "win32":
        if is_app_footprint:
            launcher = _inspect_windows_new_footprint_launcher(
                root, registry=registry, enforce_length_limit=enforce_length_limit,
            )
            approval_ok = launcher["approval_state"] not in (
                "unreadable", "malformed", "unavailable",
            )
            if not slot_valid:
                status = "slot-unusable"
            elif not receipt_required_ok:
                status = "install-receipt-missing"
            elif launcher["footprint_selector"] != "new":
                status = "footprint-not-new"
            elif launcher["present"] is None or not approval_ok:
                status = "unknown"
            elif not launcher["present"]:
                status = "launcher-missing"
            elif not launcher["matches_expected_command"]:
                status = "launcher-mismatch"
            elif launcher["enabled"] is False:
                status = "disabled-by-operator"
            elif launcher["script_state"] != "matches-canonical":
                status = "script-invalid"
            else:
                # Registry + exact canonical script + slot check passed; full Task Scheduler
                # legacy conflict verification remains with worktree-manager convergence.
                status = "configured"
            install_valid: bool | None = (
                None
                if launcher["present"] is None or not approval_ok
                else (
                    slot_valid
                    and receipt_required_ok
                    and launcher["footprint_selector"] == "new"
                    and launcher["present"] is True
                    and launcher["matches_expected_command"] is True
                    and launcher["script_state"] == "matches-canonical"
                )
            )
        else:
            wrapper = root / "start-agent-bridge.ps1"
            launcher = {
                "kind": "scheduled-task",
                "task_name": "Agent Bridge",
                "script_path": str(wrapper),
                "script_present": _is_ordinary_file(wrapper),
                "verification_scope": "slot-and-wrapper-only",
                "task_scheduler_inspected": False,
            }
            status = "slot-selected" if slot_valid else "slot-unusable"
            install_valid = slot_valid
    else:
        if not slot_valid:
            status = "slot-unusable"
            install_valid = False
        elif not receipt_required_ok:
            status = "install-receipt-missing"
            install_valid = False
        else:
            status = "slot-selected"
            install_valid = True

    return {
        "status": status,
        "install_valid": install_valid,
        "selected_version": selected_version,
        "effective_selector": effective_selector,
        "slot": slot_summary,
        "launcher": launcher,
    }


RELAY_UNAVAILABLE = "credential_relay_unavailable"


def relay_degraded_reason(info: dict[str, Any]) -> str | None:
    error = info.get("credential_relay_error")
    if info.get("credential_relay_ready") is False and (
        info.get("credential_relay_expected") is True or error
    ):
        return str(error or "adoption_pending")
    return None


def classify_observation_error(error: str) -> str:
    lowered = error.lower()
    if "retained cutover evidence" in lowered:
        return "retained_cutover_evidence"
    if "newer than the selected runtime" in lowered:
        return "serving_newer_than_selected"
    if "protocol version" in lowered:
        return "serving_protocol_mismatch"
    if "profile identity is unconfirmed" in lowered:
        return "serving_profile_unconfirmed"
    if "service markers exist" in lowered:
        return "service_markers_without_route"
    if "credential" in lowered:
        return "credential_unavailable"
    if lowered in ("serving_not_ready", "serving_draining", "routed_active_unverified"):
        return lowered
    return "serving_unverified"


def evaluate_adoption(
    *,
    relaunch: dict[str, Any],
    live_state: str,
    live_version: str | None = None,
    comparison_relation: str | None = None,
    error: str | None = None,
    owner_action: str | None = None,
) -> dict[str, Any]:
    """Classify adoption state distinctly from install validity and live serving."""
    install_valid = relaunch.get("install_valid")
    selected_version = relaunch.get("selected_version")
    relaunch_status = relaunch.get("status")

    if live_state == "degraded":
        from .relay_recovery import RELAY_UNAVAILABLE

        return {
            "state": "degraded",
            "reason": error or RELAY_UNAVAILABLE,
            "install_valid": install_valid,
            "owner_action": owner_action or "agent-bridge service status",
        }
    if live_state == "forwarded":
        return {
            "state": "forwarded",
            "reason": "forwarded_route",
            "install_valid": install_valid,
            "owner_action": None,
        }
    if live_state == "inactive":
        return {
            "state": "inactive",
            "reason": "no_active_daemon",
            "install_valid": install_valid,
            "owner_action": None,
        }
    if error is not None or live_state != "serving":
        reason = classify_observation_error(error) if error else "serving_unverified"
        action = "agent-bridge deploy --recover" if reason == "retained_cutover_evidence" else None
        return {
            "state": "unknown",
            "reason": reason,
            "install_valid": install_valid,
            "owner_action": action,
        }
    if relaunch_status == "disabled-by-operator":
        return {
            "state": "unknown",
            "reason": "relaunch_launcher_disabled",
            "install_valid": install_valid,
            "owner_action": None,
        }
    if not selected_version or relaunch_status not in ("configured", "slot-selected"):
        return {
            "state": "unknown",
            "reason": "relaunch_target_unverified",
            "install_valid": install_valid,
            "owner_action": None,
        }

    relation = comparison_relation
    if relation is None and live_version is not None:
        from .daemon_skew import _compare_versions

        relation = _compare_versions(live_version, selected_version)

    if relation == "current":
        return {
            "state": "current",
            "reason": "serving_matches_selected",
            "install_valid": install_valid,
            "predecessor_retirement_verified": False,
            "consumer_continuity": "unverified",
            "owner_action": None,
        }
    if relation in ("older", "different-source", "different_build"):
        return {
            "state": "deferred",
            "reason": "predecessor_still_serving",
            "install_valid": install_valid,
            "owner_action": owner_action or "worktree-manager update",
        }
    if relation == "newer":
        return {
            "state": "unknown",
            "reason": "serving_newer_than_selected",
            "install_valid": install_valid,
            "owner_action": None,
        }
    if relation == "profile_unconfirmed":
        return {
            "state": "unknown",
            "reason": "serving_profile_unconfirmed",
            "install_valid": install_valid,
            "owner_action": None,
        }
    return {
        "state": "unknown",
        "reason": "serving_comparison_unconfirmed",
        "install_valid": install_valid,
        "owner_action": None,
    }
