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
_LOGON_MARKER = "# copilot-extensions-new-footprint-logon: 1"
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


def _resolve_slot_dir(root: Path, version: str) -> Path | None:
    versions = root / "versions"
    try:
        from ._installation_slot_binding import find_short_runtime_slot

        short = find_short_runtime_slot(versions, version)
    except (OSError, ValueError):
        return None
    except ImportError:
        short = None
    return short if short is not None else versions / version


def _inspect_slot(root: Path, version: str | None, *, platform_name: str) -> dict[str, Any]:
    if version is None:
        return {
            "version": None,
            "complete": False,
            "interpreter_present": False,
            "install_success_present": False,
            "install_success_matches": False,
        }
    slot = _resolve_slot_dir(root, version)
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
    root: Path, *, registry: Any = None,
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
                    text = script_path.read_text(encoding="utf-8")
                    has_marker = text.startswith(_LOGON_MARKER)
                    has_source_start = "'__source-start'" in text and "'agent_bridge'" in text
                    script_state = "marker-present" if (has_marker and has_source_start) else "unrecognized"
            except (OSError, UnicodeError):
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
    entry = run_map.get(_BRIDGE_RUN_NAME.casefold())
    present = entry is not None
    value_name = entry[0] if entry is not None else _BRIDGE_RUN_NAME
    matches = (
        entry is not None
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

    current_ver = _read_selector(root, "current-version")
    lkg_ver = _read_selector(root, "last-known-good")
    current_slot = _inspect_slot(root, current_ver, platform_name=plat)
    lkg_slot = _inspect_slot(root, lkg_ver, platform_name=plat)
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
        # Bridge's __source-start requires current-version to match.
        slot_valid = current_ver == lkg_ver
    else:
        effective_selector = None
        selected_version = current_ver or lkg_ver
        slot_summary = current_slot if current_ver else lkg_slot
        slot_valid = False

    launcher: dict[str, Any] | None = None
    is_app_footprint = uses_application_install_dir(root)
    receipt_required_ok = (
        bool(slot_summary["install_success_matches"]) if is_app_footprint else True
    )
    if plat == "win32":
        if is_app_footprint:
            launcher = _inspect_windows_new_footprint_launcher(root, registry=registry)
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
            elif launcher["script_state"] != "marker-present":
                status = "script-invalid"
            else:
                # Registry + marker + slot check passed; full Task Scheduler & canonical
                # script-byte verification remains with worktree-manager convergence.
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
                    and launcher["script_state"] == "marker-present"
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


def classify_observation_error(error: str) -> str:
    lowered = error.lower()
    if "retained cutover evidence" in lowered:
        return "retained_cutover_evidence"
    if "newer than the selected runtime" in lowered:
        return "serving_newer_than_selected"
    if "protocol version" in lowered:
        return "serving_protocol_mismatch"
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
        from .serving_reconcile import ServingReconcileError, compare_serving_version

        try:
            relation = compare_serving_version(live_version, selected_version)
        except ServingReconcileError:
            relation = "incomparable"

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
            "owner_action": owner_action or "agent-bridge deploy --reconcile-serving",
        }
    if relation == "newer":
        return {
            "state": "unknown",
            "reason": "serving_newer_than_selected",
            "install_valid": install_valid,
            "owner_action": None,
        }
    return {
        "state": "unknown",
        "reason": "serving_comparison_unconfirmed",
        "install_valid": install_valid,
        "owner_action": None,
    }
