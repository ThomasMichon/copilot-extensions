"""Read-only verification of Windows ``install-footprint=new`` logon registrations.

Verifies the authoritative Windows user-logon launcher registration
(``HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run\\copilot-extensions-<app>``
-> ``<home>\\.copilot-extensions\\apps\\<app>\\logon.ps1`` -> selected complete
slot) independently of live daemon serving state, and separately classifies
legacy Windows registrations (such as a disabled ``\\Agent Bridge`` scheduled
task pointing to ``~/.agent-bridge/start-agent-bridge.ps1``).

Strictly read-only: never writes registry values, never creates/modifies files,
never toggles or runs Scheduled Tasks, and never starts or signals daemons.
"""

from __future__ import annotations

from collections.abc import Callable
import ctypes
import errno
import json
import os
from pathlib import Path
import stat
import sys
import time
from typing import Any

from . import footprint_migration_registration_backends as backends
from . import footprint_migration_registrations as registrations_mod
from . import footprint_migration_state as states
from . import windows_logon_startup as logon

_ERROR_NO_MORE_ITEMS = 259
_REG_SZ_KINDS = frozenset({1, 2})  # REG_SZ, REG_EXPAND_SZ
_REG_BINARY_KIND = 3
_STARTUP_APPROVED_LEN = 12
_ENABLED_FIRST_BYTES = frozenset({0x02, 0x06})
_DISABLED_FIRST_BYTES = frozenset({0x03, 0x07})
_MAX_SCRIPT_BYTES = 64 * 1024
_MAX_RECEIPT_BYTES = 16 * 1024
_MAX_POLICY_BYTES = 65536
_MAX_VAULT_CONFIG_BYTES = 4096
_DISPATCH_ACTIONS = frozenset({
    "coordinator-replacement",
    "supervisor-self-update",
    "worker-admission",
    "automatic-runtime-reconcile",
    "runtime-activation",
    "supervisor-reconcile",
})
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


def _default_pid_alive(pid: int) -> bool | None:
    """Read-only process liveness probe; returns ``None`` when liveness cannot be verified."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                err = ctypes.get_last_error()
                if err == 87:  # ERROR_INVALID_PARAMETER (PID does not exist)
                    return False
                if err == 5:  # ERROR_ACCESS_DENIED (process exists)
                    return True
                return None
            try:
                exit_code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return None
                return exit_code.value == _STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001 - fail closed on unexpected ctypes error
            return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as error:
        if error.errno == errno.ESRCH:
            return False
        if error.errno == errno.EPERM:
            return True
        return None


def _read_footprint_selector(suite: Path) -> str:
    """Exact-byte selector matching ``logon.ps1`` (bare token, LF, or CRLF only)."""
    selector_path = suite / "install-footprint"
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


def _scan_tasks_strict(
    backend: backends.WindowsBackend,
) -> tuple[list[backends.Registration], str | None]:
    """Scan Scheduled Tasks fail-closed: blank, non-list, or partial JSON is a scan error."""
    try:
        code, out, err = backend.powershell(backends._LIST_TASKS, {})
    except Exception as error:  # noqa: BLE001 - fail closed on backend error
        return [], f"{type(error).__name__}: {error}"
    if code != 0:
        return [], f"listing scheduled tasks exited {code}: {err.strip()}"
    if not isinstance(out, str) or not out.strip():
        return [], "listing scheduled tasks returned empty output"
    try:
        parsed = json.loads(out)
    except ValueError as error:
        return [], f"unreadable scheduled task list: {error}"
    if not isinstance(parsed, list):
        return [], "scheduled task list is not a JSON array"

    rows: list[backends.Registration] = []
    for item in parsed:
        if not isinstance(item, dict):
            return [], "scheduled task entry is not an object"
        path = item.get("path")
        name = item.get("name")
        if not isinstance(path, str) or not isinstance(name, str) or not name:
            return [], "scheduled task entry is missing path or name"
        if "actions" not in item or not isinstance(item["actions"], list):
            return [], "scheduled task entry is missing explicit actions list"
        actions_list: list[dict[str, Any]] = []
        for action in item["actions"]:
            if (
                not isinstance(action, dict)
                or not isinstance(action.get("execute"), str)
                or not isinstance(action.get("arguments"), str)
                or (
                    action.get("directory") is not None
                    and not isinstance(action.get("directory"), str)
                )
            ):
                return [], "scheduled task entry has malformed action object"
            actions_list.append(action)
        if "enabled" in item:
            if not isinstance(item["enabled"], bool):
                return [], "scheduled task entry has non-boolean enabled field"
            enabled = item["enabled"]
        elif isinstance(item.get("state"), str):
            enabled = item["state"] != "Disabled"
        else:
            return [], "scheduled task entry is missing enabled/state"
        rows.append(
            backends.Registration(
                backends.TASK,
                f"{path}{name}",
                backends._task_command(actions_list),
                enabled=enabled,
                running=item.get("state") == "Running",
                modifiable=(
                    item["modifiable"] if isinstance(item.get("modifiable"), bool) else None
                ),
                unmodifiable_reason=(
                    item["unmodifiableReason"]
                    if isinstance(item.get("unmodifiableReason"), str)
                    and item["unmodifiableReason"]
                    else None
                ),
            )
        )
    return rows, None


def _read_ledger_strict(home: Path) -> tuple[dict[str, dict[str, Any]], str | None]:
    try:
        raw = registrations_mod.read_ledger(home)
    except (OSError, ValueError, TypeError, AttributeError) as error:
        return {}, f"{type(error).__name__}: {error}"
    if not isinstance(raw, dict) or any(
        not isinstance(key, str) or not isinstance(val, dict) for key, val in raw.items()
    ):
        return {}, "registration ledger held map is malformed"
    return raw, None


def _inspect_dispatch_action_controls(app_root: Path) -> tuple[str | None, str | None]:
    """Read-only check mirroring ``agent_dispatch.action_policy.evaluate_action``."""
    controls_path = app_root / "action-controls.json"
    if not os.path.lexists(controls_path):
        return None, None
    if not _is_ordinary_file(controls_path):
        return "admission-blocked", "action-controls.json is not an ordinary file"
    try:
        if controls_path.stat().st_size > _MAX_POLICY_BYTES:
            return "admission-blocked", "action-controls.json exceeds byte bound"
        doc = json.loads(controls_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        return "admission-blocked", "action-controls.json is unreadable or malformed"
    if not isinstance(doc, dict):
        return "admission-blocked", "action-controls.json is not an object"
    for action, record in doc.items():
        if action not in _DISPATCH_ACTIONS:
            return "admission-blocked", f"action-controls.json contains unsupported action: {action}"
        if not isinstance(record, dict) or type(record.get("disabled")) is not bool:
            return "admission-blocked", f"action-controls.json entry for {action} is invalid"
        if record.get("reason") is not None and not isinstance(record["reason"], str):
            return "admission-blocked", f"action-controls.json reason for {action} is invalid"
    target = doc.get("automatic-runtime-reconcile")
    if isinstance(target, dict) and target.get("disabled") is True:
        reason = target.get("reason")
        detail = f"automatic-runtime-reconcile disabled ({reason})" if reason else "automatic-runtime-reconcile disabled"
        return "admission-blocked", detail
    return None, None


def _inspect_app_admission(app: str, app_root: Path) -> tuple[str | None, str | None]:
    """Check app-specific local admission inputs that ``logon.ps1`` evaluates before launch.

    Returns ``(verdict_override, detail)`` or ``(None, None)`` when admitted.
    """
    if app == "agent-dispatch":
        policy_path = app_root / "installation.json"
        if os.path.lexists(policy_path):
            if not _is_ordinary_file(policy_path):
                return "admission-blocked", "installation.json is not an ordinary file"
            try:
                if policy_path.stat().st_size > _MAX_POLICY_BYTES:
                    return "admission-blocked", "installation.json exceeds byte bound"
                doc = json.loads(policy_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, ValueError):
                return "admission-blocked", "installation.json is unreadable or malformed"
            if not isinstance(doc, dict):
                return "admission-blocked", "installation.json is not an object"
            inst = doc.get("installation")
            local = inst.get("local") if isinstance(inst, dict) else None
            if isinstance(local, dict):
                if local.get("windows_scheduled_task") == "absent":
                    return "opted-out", "windows_scheduled_task=absent"
                if local.get("start_coordinator") is False and local.get("start_supervisor") is False:
                    return "opted-out", "start_coordinator=false and start_supervisor=false"
        return _inspect_dispatch_action_controls(app_root)

    if app == "agent-vault":
        cfg_path = app_root / logon.LOGON_CONFIG_NAME
        if not os.path.lexists(cfg_path):
            return None, None
        if not _is_ordinary_file(cfg_path):
            return "admission-blocked", "logon-config.json is not an ordinary file"
        try:
            if cfg_path.stat().st_size > _MAX_VAULT_CONFIG_BYTES:
                return "admission-blocked", "logon-config.json exceeds byte bound"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return "admission-blocked", "logon-config.json is unreadable or malformed"
        if (
            not isinstance(cfg, dict)
            or cfg.get("schema") != logon.LOGON_CONFIG_SCHEMA
            or cfg.get("version") != 1
            or not isinstance(cfg.get("configuration_root"), str)
            or not cfg["configuration_root"]
        ):
            return "admission-blocked", "logon-config.json schema or configuration_root is invalid"
        cfg_root = Path(cfg["configuration_root"])
        if not cfg_root.is_absolute() or not _is_ordinary_dir(cfg_root):
            return "admission-blocked", "vault configuration_root is unavailable or non-ordinary"
    return None, None


def _is_ordinary_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    return not logon._has_reparse_component(path)


def _is_ordinary_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    return not logon._has_reparse_component(path)


def _read_registry_map(
    registry: Any, subkey: str,
) -> tuple[dict[str, tuple[str, object, int]] | None, str | None]:
    """Read HKCU ``subkey`` values keyed by casefolded value name.

    Returns ``(values, error)``. Missing keys return ``({}, None)``; unreadable
    keys or non-EOF enumeration errors fail closed with ``(None, reason)``.
    """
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
    """Return ``(state, enabled)`` for one ``StartupApproved\\Run`` entry."""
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
    first = raw[0]
    if first in _ENABLED_FIRST_BYTES:
        return "enabled", True
    if first in _DISABLED_FIRST_BYTES:
        return "disabled", False
    return "malformed", None


def _active_holds(
    suite: Path, *, pid_alive: Callable[[int], bool | None] = _default_pid_alive,
) -> list[str]:
    """Report active migration fence or maintenance holds that cause logon.ps1 to exit 0."""
    holds: list[str] = []
    fence = suite / "footprint-migration" / "fence"
    if os.path.lexists(fence):
        try:
            if not _is_ordinary_file(fence):
                holds.append("migration-fence-unverified")
            else:
                parts = fence.read_text(encoding="utf-8").split()
                if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
                    holds.append("migration-fence-malformed")
                elif int(time.time()) < int(parts[1]):
                    alive = pid_alive(int(parts[0]))
                    if alive is True:
                        holds.append("migration-fence")
                    elif alive is None:
                        holds.append("migration-fence-unverified")
        except (OSError, UnicodeError, ValueError):
            holds.append("migration-fence-unverified")
    if os.path.lexists(suite / "maintenance"):
        holds.append("maintenance-marker")
    maint_json = suite / "maintenance.json"
    if os.path.lexists(maint_json):
        try:
            if not _is_ordinary_file(maint_json):
                holds.append("maintenance-json-unverified")
            else:
                doc = json.loads(maint_json.read_text(encoding="utf-8"))
                if isinstance(doc, dict) and doc.get("version") == 1 and (
                    doc.get("status") == "active"
                    or doc.get("schema") == "copilot-extensions.installation-maintenance"
                ):
                    holds.append("maintenance-active")
        except (OSError, UnicodeError, ValueError):
            holds.append("maintenance-json-unverified")
    return holds


def _inspect_slot(app_root: Path, version: str | None) -> dict[str, Any]:
    if version is None:
        return {
            "version": None,
            "complete": False,
            "interpreter_present": False,
            "install_success_present": False,
            "install_success_matches": False,
        }
    slot = app_root / "versions" / version
    if not _is_ordinary_dir(slot):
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
            if logon._COMPLETE_RE.fullmatch(raw) is not None:
                parsed = json.loads(raw)
                complete = isinstance(parsed, dict) and parsed.get("version") == version
        except (OSError, UnicodeError, ValueError):
            complete = False
    interpreter_present = any(
        _is_ordinary_file(candidate)
        for candidate in (
            slot / ".venv" / "Scripts" / "python.exe",
            slot / "Scripts" / "python.exe",
        )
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


def _inspect_slot_selection(app: str, app_root: Path) -> dict[str, Any]:
    if not _is_ordinary_dir(app_root):
        return {
            "state": "missing",
            "effective_selector": None,
            "selected_version": None,
            "bridge_callback_admits": None if app != "agent-bridge" else False,
            "current_version": _inspect_slot(app_root, None),
            "last_known_good": _inspect_slot(app_root, None),
        }
    current_ver = logon._read_selector_version(app_root, "current-version")
    lkg_ver = logon._read_selector_version(app_root, "last-known-good")
    current_info = _inspect_slot(app_root, current_ver)
    lkg_info = _inspect_slot(app_root, lkg_ver)
    current_usable = current_info["complete"] and current_info["interpreter_present"]
    lkg_usable = lkg_info["complete"] and lkg_info["interpreter_present"]

    if current_usable:
        return {
            "state": "complete",
            "effective_selector": "current-version",
            "selected_version": current_ver,
            "bridge_callback_admits": True if app == "agent-bridge" else None,
            "current_version": current_info,
            "last_known_good": lkg_info,
        }
    if lkg_usable:
        # Bridge's __source-start (_check_selection) strictly requires current-version
        # to match the executing slot; logon.ps1 falling back to last-known-good
        # would be rejected by Bridge unless current-version also matches.
        bridge_admits = (current_ver == lkg_ver) if app == "agent-bridge" else None
        return {
            "state": "lkg-fallback-rejected-by-callback" if bridge_admits is False else "lkg-fallback",
            "effective_selector": "last-known-good",
            "selected_version": lkg_ver,
            "bridge_callback_admits": bridge_admits,
            "current_version": current_info,
            "last_known_good": lkg_info,
        }
    return {
        "state": "unusable" if (current_ver or lkg_ver) else "missing",
        "effective_selector": None,
        "selected_version": current_ver or lkg_ver,
        "bridge_callback_admits": False if app == "agent-bridge" else None,
        "current_version": current_info,
        "last_known_good": lkg_info,
    }


def _inspect_script(spec: logon.ResidentServiceSpec, script_path: Path) -> str:
    if not os.path.lexists(script_path):
        return "missing"
    if not _is_ordinary_file(script_path):
        return "non-ordinary-or-reparse"
    try:
        if script_path.stat().st_size > _MAX_SCRIPT_BYTES:
            return "oversized"
        actual = script_path.read_bytes()
    except OSError:
        return "unreadable"
    expected = logon.render_logon_script(spec).encode("utf-8")
    return "matches-canonical" if actual == expected else "content-mismatch"


def _legacy_apps_in_command(matcher: registrations_mod.Matcher, command: str) -> tuple[str, ...]:
    """Return only the apps whose legacy root appears in ``command`` (including MIXED commands)."""
    match = matcher.match(command)
    if match is None or match.side not in (registrations_mod.LEGACY, registrations_mod.MIXED):
        return ()
    if match.side == registrations_mod.LEGACY:
        return match.apps
    normalized = matcher.normalize(command)
    return tuple(sorted({
        app
        for root, app, side in matcher.roots
        if side == registrations_mod.LEGACY and matcher._names(normalized, root)
    }))


def _legacy_entries_for_app(
    app: str,
    matched_legacy: list[tuple[backends.Registration, tuple[str, ...], str]],
    held_ledger: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for reg, legacy_apps, match_side in matched_legacy:
        if app not in legacy_apps:
            continue
        ledger_entry = held_ledger.get(reg.key)
        migration_held = (
            isinstance(ledger_entry, dict)
            and ledger_entry.get("kind") == reg.kind
            and ledger_entry.get("name") == reg.name
            and ledger_entry.get("command") == reg.command
            and ledger_entry.get("restoreOn") == registrations_mod.LEGACY
        )
        if reg.enabled:
            state = "active-conflict"
            provenance = "enabled"
        else:
            state = "disabled-superseded"
            provenance = "migration-held" if migration_held else "unledgered-disabled"
        rows.append({
            "kind": reg.kind,
            "name": reg.name,
            "enabled": reg.enabled,
            "side": match_side,
            "state": state,
            "ledger_provenance": provenance,
            "held_in_ledger": migration_held,
            "proves_new_relaunch": False,
        })
    rows.sort(key=lambda item: (item["kind"], item["name"]))
    return rows


def inspect(
    home: Path,
    *,
    backend: backends.WindowsBackend | None = None,
    enforce_length_limit: bool = True,
    pid_alive: Callable[[int], bool | None] = _default_pid_alive,
) -> dict[str, Any]:
    """Read-only verification of Windows ``install-footprint=new`` logon launchers."""
    suite = states.suite_root(home)
    selector = _read_footprint_selector(suite)
    apps_root = suite / "apps"
    if selector != "new":
        return {
            "schema": "copilot-extensions.windows-autostart",
            "version": 1,
            "mode": "read-only",
            "scope": "relaunch-selection-only",
            "live_serving_inspected": False,
            "state": "unavailable",
            "reason": f"install-footprint={selector}",
            "selector": selector,
            "holds": [],
            "applications": [],
        }

    if backend is None:
        backend = backends.WindowsBackend()
    registry = backend.registry

    run_map, run_err = _read_registry_map(registry, backends.RUN_KEY)
    approval_map, approval_err = _read_registry_map(registry, backends.APPROVED_KEY)
    tasks, task_error = _scan_tasks_strict(backend)
    held_ledger, ledger_error = _read_ledger_strict(home)

    matcher = registrations_mod.Matcher(home, windows=True)
    legacy_regs: list[tuple[backends.Registration, tuple[str, ...], str]] = []
    for reg in tasks:
        match = matcher.match(reg.command)
        if match is not None and match.side in (registrations_mod.LEGACY, registrations_mod.MIXED):
            legacy_apps = _legacy_apps_in_command(matcher, reg.command)
            if legacy_apps:
                legacy_regs.append((reg, legacy_apps, match.side))
    if run_map is not None:
        for _folded, (orig_name, data, kind) in run_map.items():
            if kind not in _REG_SZ_KINDS or not isinstance(data, str):
                continue
            match = matcher.match(data)
            if match is not None and match.side in (registrations_mod.LEGACY, registrations_mod.MIXED):
                legacy_apps = _legacy_apps_in_command(matcher, data)
                if not legacy_apps:
                    continue
                _app_state, enabled = _classify_approval(approval_map, approval_err, orig_name)
                legacy_regs.append((
                    backends.Registration(
                        backends.RUN_VALUE, orig_name, data,
                        enabled=True if enabled is None else enabled,
                    ),
                    legacy_apps,
                    match.side,
                ))

    holds = _active_holds(suite, pid_alive=pid_alive)
    app_reports: list[dict[str, Any]] = []
    scan_errors: list[str] = []
    if run_err:
        scan_errors.append(f"hkcu-run: {run_err}")
    if approval_err:
        scan_errors.append(f"startup-approved: {approval_err}")
    if task_error:
        scan_errors.append(f"scheduled-tasks: {task_error}")
    if ledger_error:
        scan_errors.append(f"registration-ledger: {ledger_error}")

    for spec in logon.RESIDENT_SERVICES:
        app_root = apps_root / spec.app
        script_path = app_root / logon.LOGON_SCRIPT_NAME
        try:
            expected_cmd = (
                logon.run_command(script_path)
                if enforce_length_limit
                else (
                    "conhost.exe --headless powershell.exe -NoProfile -ExecutionPolicy Bypass "
                    f'-WindowStyle Hidden -File "{script_path}"'
                )
            )
            cmd_error = None
        except ValueError as error:
            expected_cmd = ""
            cmd_error = str(error)

        slot_info = _inspect_slot_selection(spec.app, app_root)
        script_state = _inspect_script(spec, script_path)

        run_entry = None if run_map is None else run_map.get(spec.run_name.casefold())
        run_present = run_entry is not None
        run_value_name = run_entry[0] if run_entry is not None else spec.run_name
        run_value_data = run_entry[1] if run_entry is not None else None
        run_value_kind = run_entry[2] if run_entry is not None else None
        run_matches = (
            run_present
            and run_value_kind in _REG_SZ_KINDS
            and isinstance(run_value_data, str)
            and bool(expected_cmd)
            and logon._is_owned_script_command(run_value_data, expected_cmd)
        )
        approval_state, enabled = (
            _classify_approval(approval_map, approval_err, run_value_name)
            if run_present
            else ("absent", None)
        )

        legacy_rows = _legacy_entries_for_app(spec.app, legacy_regs, held_ledger)
        has_legacy_conflict = any(row["state"] == "active-conflict" for row in legacy_rows)
        admission_verdict, admission_detail = _inspect_app_admission(spec.app, app_root)
        effective_slot = (
            slot_info["current_version"]
            if slot_info["effective_selector"] == "current-version"
            else slot_info["last_known_good"]
        )
        slot_admitted = slot_info["state"] in ("complete", "lkg-fallback")
        receipt_matches = bool(effective_slot["install_success_matches"])
        receipt_present = bool(effective_slot["install_success_present"])

        if scan_errors or cmd_error or (run_present and approval_state in ("unreadable", "malformed")):
            verdict = "unknown"
        elif has_legacy_conflict:
            verdict = "legacy-conflict"
        elif not run_present:
            verdict = "launcher-missing"
        elif not run_matches:
            verdict = "launcher-mismatch"
        elif enabled is False:
            verdict = "disabled-by-operator"
        elif script_state != "matches-canonical":
            verdict = "script-invalid"
        elif not slot_admitted:
            verdict = "slot-unusable"
        elif not receipt_matches:
            verdict = "install-receipt-mismatch" if receipt_present else "install-receipt-missing"
        elif admission_verdict is not None:
            verdict = admission_verdict
        elif holds:
            verdict = "held"
        else:
            verdict = "verified"

        app_reports.append({
            "application": spec.app,
            "relaunch_selection": verdict,
            "authoritative_launcher": {
                "kind": backends.RUN_VALUE,
                "registry_key": f"HKCU\\{backends.RUN_KEY}",
                "value_name": run_value_name,
                "expected_value_name": spec.run_name,
                "present": run_present,
                "matches_canonical": run_matches,
                "approval_state": approval_state,
                "enabled": enabled,
                "script_path": str(script_path),
                "script_state": script_state,
                **({"command_error": cmd_error} if cmd_error else {}),
            },
            "slot": slot_info,
            "admission": {
                "state": admission_verdict or "admitted",
                **({"detail": admission_detail} if admission_detail else {}),
            },
            "legacy_policy": "superseded-when-disabled",
            "legacy_registrations": legacy_rows,
            "holds": list(holds),
        })

    if scan_errors:
        overall = "unknown"
    elif all(row["relaunch_selection"] == "verified" for row in app_reports):
        overall = "verified"
    else:
        overall = "attention-needed"

    return {
        "schema": "copilot-extensions.windows-autostart",
        "version": 1,
        "mode": "read-only",
        "scope": "relaunch-selection-only",
        "live_serving_inspected": False,
        "state": overall,
        "selector": selector,
        "holds": holds,
        "scan_errors": scan_errors,
        "applications": app_reports,
    }
