"""Bridge service-owned automatic graceful adoption of newly selected slots.

Install publication (writing a complete slot, ``install-success.json``, and
``current-version``) remains independent of live serving cutover. The active
primary Bridge daemon periodically checks whether a distinct, strictly valid
successor slot is selected and, when all fail-closed safety gates pass,
launches that selected slot's own Python detached to run Bridge's guarded
``deploy --reconcile-serving`` cutover pinned to the observed selection and
incumbent identity.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import stat
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from zdd import breadcrumb, cutover_lock, diagnostics, routing

from . import __version__
from .adoption_diagnostics import (
    _COMPLETE_RE,
    _MAX_RECEIPT_BYTES,
    _VERSION_RE,
    _is_ordinary_dir,
    _is_ordinary_file,
    _read_footprint_selector,
    _resolve_inspection_root,
    _resolve_slot_dir,
)
from .config import config_dir
from .daemon_skew import _compare_versions, _executing_in_selected_slot
from .elevated import is_subdaemon
from .install_paths import (
    CONFIG_DIR_ENV,
    INSTALL_DIR_ENV,
    normalized_path,
    uses_application_install_dir,
    uses_legacy_install_dir,
)
from .routing_state import active_route_is_forward

if TYPE_CHECKING:
    from fastapi import FastAPI

    from .loop_governance import LoopGovernance

log = logging.getLogger("agent-bridge")

_AUTO_ADOPT_ENV = "AGENT_BRIDGE_AUTO_ADOPT"
_INITIAL_DELAY_ENV = "AGENT_BRIDGE_AUTO_ADOPT_INITIAL_DELAY_SECONDS"
_POLL_ENV = "AGENT_BRIDGE_AUTO_ADOPT_POLL_SECONDS"
_HEALTH_TIMEOUT_ENV = "AGENT_BRIDGE_AUTO_ADOPT_HEALTH_TIMEOUT_SECONDS"
_DRAIN_TIMEOUT_ENV = "AGENT_BRIDGE_AUTO_ADOPT_DRAIN_TIMEOUT_SECONDS"
_BACKOFF_BASE_ENV = "AGENT_BRIDGE_AUTO_ADOPT_BACKOFF_BASE_SECONDS"
_BACKOFF_MAX_ENV = "AGENT_BRIDGE_AUTO_ADOPT_BACKOFF_MAX_SECONDS"

_FALSY = frozenset({"0", "false", "no", "off"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_MAX_CONTROL_BYTES = 16 * 1024
_MAX_OUTCOME_BYTES = 16 * 1024
_REQUEST_PREFIX = "auto-adopt-request-"
_REQUEST_FILENAME_RE = re.compile(r"^auto-adopt-request-[0-9a-f]{32}\.json$")
_LAST_OUTCOME_FILENAME = "auto-adopt-last.json"
_ALLOWED_OUTCOME_REASONS = frozenset({
    "cutover_lock_held",
    "cutover_failed",
    "drain_timeout",
    "footprint_migration_fence",
    "footprint_not_new",
    "health_timeout",
    "helper_deferred",
    "helper_not_in_selected_slot",
    "helper_version_mismatch",
    "incumbent_changed",
    "install_receipt_invalid",
    "install_receipt_missing",
    "install_root_mismatch",
    "config_root_mismatch",
    "maintenance_active",
    "no_serving_incumbent",
    "publication_refused",
    "revalidation_failed",
    "rollback_completed",
    "selection_changed",
    "slot_dir_changed",
    "slot_incomplete",
    "slot_interpreter_missing",
    "slot_invalid",
    "slot_missing_or_invalid",
    "target_slot_unsupported",
    "update_in_progress",
    "retained_cutover_breadcrumb",
    "relation_current",
    "relation_newer",
    "relation_profile_unconfirmed",
    "relation_incomparable",
    "relation_different",
})
_SCRUBBED_PYTHON_ENV = frozenset({
    "PYTHONHOME",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "UV_PROJECT",
    "UV_PROJECT_ENVIRONMENT",
    "__PYVENV_LAUNCHER__",
})
_FENCE_DIGITS_RE = re.compile(r"^\d+$")


@dataclass(frozen=True)
class AutoAdoptSettings:
    enabled: bool
    initial_delay_seconds: float
    poll_seconds: float
    health_timeout_seconds: float
    drain_timeout_seconds: float
    backoff_base_seconds: float
    backoff_max_seconds: float


@dataclass(frozen=True)
class AutoAdoptPlan:
    install_root: Path
    config_root: Path
    target_version: str
    slot_dir: Path
    slot_python: Path
    incumbent_pid: int
    incumbent_process_start_time: str
    incumbent_generation: int
    incumbent_version: str


@dataclass(frozen=True)
class AutoAdoptEvaluation:
    state: str
    reason: str | None
    target_version: str | None = None
    plan: AutoAdoptPlan | None = None


def _env_float(
    name: str, default: float, *, minimum: float, maximum: float | None = None,
) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if value != value:  # NaN
        return default
    value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def auto_adopt_settings() -> AutoAdoptSettings:
    raw_enabled = os.environ.get(_AUTO_ADOPT_ENV, "").strip().lower()
    if is_subdaemon():
        enabled = False
    elif raw_enabled in _FALSY:
        enabled = False
    elif raw_enabled in _TRUTHY:
        enabled = True
    else:
        # Default ON on Windows (where no user-systemd service manager owns
        # cutover); default OFF on POSIX unless explicitly opted in.
        enabled = sys.platform == "win32"
    backoff_base = _env_float(_BACKOFF_BASE_ENV, 30.0, minimum=0.2)
    backoff_max = _env_float(_BACKOFF_MAX_ENV, 900.0, minimum=backoff_base)
    return AutoAdoptSettings(
        enabled=enabled,
        initial_delay_seconds=_env_float(_INITIAL_DELAY_ENV, 15.0, minimum=0.1),
        poll_seconds=_env_float(_POLL_ENV, 30.0, minimum=0.2),
        health_timeout_seconds=_env_float(_HEALTH_TIMEOUT_ENV, 180.0, minimum=5.0),
        drain_timeout_seconds=_env_float(_DRAIN_TIMEOUT_ENV, 60.0, minimum=1.0),
        backoff_base_seconds=backoff_base,
        backoff_max_seconds=backoff_max,
    )


def sanitize_auto_adopt_reason(raw: str | None, *, rolled_back: bool = False) -> str:
    """Map raw cutover/helper errors to allowlisted opaque codes safe for `/health`."""
    if not raw:
        return "rollback_completed" if rolled_back else "cutover_failed"
    text = raw.strip()
    if text in _ALLOWED_OUTCOME_REASONS:
        return text
    lower = text.lower()
    if "drain" in lower:
        return "drain_timeout"
    if "health" in lower:
        return "health_timeout"
    if "lock" in lower:
        return "cutover_lock_held"
    if "refus" in lower or "publish" in lower or "publication" in lower:
        return "publication_refused"
    if "breadcrumb" in lower:
        return "retained_cutover_breadcrumb"
    return "rollback_completed" if rolled_back else "cutover_failed"


class PreSpawnError(RuntimeError):
    """Error raised before child process creation was attempted."""

    process_created = False


def _utc_iso(ts: float | None = None) -> str:
    dt = (
        datetime.now(timezone.utc)
        if ts is None
        else datetime.fromtimestamp(ts, tz=timezone.utc)
    )
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def default_auto_adopt_status(
    *, enabled: bool = False, reason: str | None = None,
) -> dict[str, Any]:
    return {
        "enabled": enabled,
        "state": "idle" if enabled else "disabled",
        "target_version": None,
        "attempt_count": 0,
        "last_attempt_at": None,
        "last_outcome": None,
        "last_reason": reason if reason is not None else (None if enabled else "disabled"),
        "next_attempt_at": None,
        "last_completed": None,
    }


def read_last_auto_adopt_outcome(config_root: Path) -> dict[str, Any] | None:
    path = config_root / _LAST_OUTCOME_FILENAME
    if not _is_ordinary_file(path):
        return None
    try:
        if path.stat().st_size > _MAX_OUTCOME_BYTES:
            return None
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("reason") is not None:
        parsed = dict(parsed)
        parsed["reason"] = sanitize_auto_adopt_reason(
            str(parsed["reason"]), rolled_back=bool(parsed.get("rolled_back", False)),
        )
    return parsed


def snapshot_auto_adopt_status(app_state: Any, config_root: Path) -> dict[str, Any]:
    raw = getattr(app_state, "auto_adopt_status", None)
    status = dict(raw) if isinstance(raw, dict) else default_auto_adopt_status()
    status["last_completed"] = read_last_auto_adopt_outcome(config_root)
    return status


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    data = json.dumps(payload, sort_keys=True)
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def write_auto_adopt_outcome(config_root: Path, payload: dict[str, Any]) -> None:
    try:
        _atomic_write_json(config_root / _LAST_OUTCOME_FILENAME, payload)
    except OSError:
        log.debug("Failed to persist auto-adopt outcome", exc_info=True)


def write_auto_adopt_request(plan: AutoAdoptPlan, *, attempt_id: str) -> Path:
    req_path = plan.config_root / f"{_REQUEST_PREFIX}{attempt_id}.json"
    payload = {
        "schema_version": 1,
        "attempt_id": attempt_id,
        "install_root": str(plan.install_root.resolve()),
        "config_root": str(plan.config_root.resolve()),
        "target_version": plan.target_version,
        "expected_slot_dir": str(plan.slot_dir.resolve()),
        "incumbent_pid": plan.incumbent_pid,
        "incumbent_process_start_time": plan.incumbent_process_start_time,
        "incumbent_generation": plan.incumbent_generation,
        "incumbent_version": plan.incumbent_version,
    }
    _atomic_write_json(req_path, payload)
    return req_path


def is_valid_request_path(path: Path, expected_config_root: Path) -> bool:
    """True only when *path* is an ordinary request file directly inside *expected_config_root*."""
    if not _REQUEST_FILENAME_RE.fullmatch(path.name):
        return False
    if not _is_ordinary_file(path):
        return False
    try:
        return normalized_path(path.parent.resolve()) == normalized_path(
            expected_config_root.resolve()
        )
    except OSError:
        return False


def read_auto_adopt_request(path: Path) -> dict[str, Any]:
    if not _is_ordinary_file(path):
        raise ValueError("auto-adopt request file is missing or non-ordinary")
    if path.stat().st_size > _MAX_CONTROL_BYTES:
        raise ValueError("auto-adopt request file is oversized")
    parsed = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict) or parsed.get("schema_version") != 1:
        raise ValueError("auto-adopt request schema is invalid")
    for key in (
        "attempt_id",
        "install_root",
        "config_root",
        "target_version",
        "expected_slot_dir",
        "incumbent_process_start_time",
        "incumbent_version",
    ):
        val = parsed.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"auto-adopt request missing {key}")
    for key in ("incumbent_pid", "incumbent_generation"):
        val = parsed.get(key)
        if type(val) is not int or val <= 0:
            raise ValueError(f"auto-adopt request invalid {key}")
    for key in ("install_root", "config_root", "expected_slot_dir"):
        if not Path(parsed[key]).is_absolute():
            raise ValueError(f"auto-adopt request {key} must be absolute")
    return parsed


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        return bool(diagnostics._pid_alive(pid))
    except Exception:
        # Fail closed: if liveness cannot be observed safely (never calling
        # os.kill(pid, 0) on Windows, which calls TerminateProcess), treat the
        # fence owner as alive so migration fences are never bypassed.
        log.debug("zdd.diagnostics._pid_alive unavailable for pid %d", pid, exc_info=True)
        return True


def _suite_root_for(install_root: Path) -> Path | None:
    if uses_application_install_dir(install_root):
        return install_root.parent.parent
    if uses_legacy_install_dir(install_root):
        return Path.home() / ".copilot-extensions"
    return None


def _maintenance_blocks(directory: Path) -> bool:
    if os.path.lexists(directory / "maintenance"):
        return True
    maint_json = directory / "maintenance.json"
    if not os.path.lexists(maint_json):
        return False
    if not _is_ordinary_file(maint_json):
        return True
    try:
        if maint_json.stat().st_size > _MAX_CONTROL_BYTES:
            return True
        parsed = json.loads(maint_json.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return True
    if not isinstance(parsed, dict):
        return True
    if parsed.get("version") != 1:
        return True
    status = parsed.get("status")
    schema = parsed.get("schema")
    if status == "active" or schema == "copilot-extensions.installation-maintenance":
        return True
    if status not in ("complete", "completed", "inactive", "cleared"):
        return True
    return False


def _footprint_fence_blocks(directory: Path, *, now: float | None = None) -> bool:
    fence = directory / "footprint-migration" / "fence"
    if not os.path.lexists(fence):
        return False
    if not _is_ordinary_file(fence):
        return True
    try:
        if fence.stat().st_size > _MAX_CONTROL_BYTES:
            return True
        parts = fence.read_text(encoding="utf-8").split()
    except (OSError, UnicodeError):
        return True
    if (
        len(parts) != 3
        or not _FENCE_DIGITS_RE.fullmatch(parts[0])
        or not _FENCE_DIGITS_RE.fullmatch(parts[1])
    ):
        return True
    owner_pid = int(parts[0])
    expiry = int(parts[1])
    current_ts = time.time() if now is None else now
    if current_ts < expiry and _pid_alive(owner_pid):
        return True
    return False


def _read_strict_current_version(install_root: Path) -> tuple[str | None, str | None]:
    """Return ``(version, error_reason)`` for ``current-version``."""
    marker = install_root / "current-version"
    if not os.path.lexists(marker):
        return None, "no_selected_version"
    if not _is_ordinary_file(marker):
        return None, "selector_invalid"
    try:
        if marker.stat().st_size > 256:
            return None, "selector_invalid"
        value = marker.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        return None, "selector_unreadable"
    if not value or _VERSION_RE.fullmatch(value) is None:
        return None, "selector_invalid"
    return value, None


def _slot_site_packages_dirs(slot: Path) -> list[Path]:
    """Return candidate ``site-packages`` directories inside *slot*."""
    dirs: list[Path] = []
    for base in (slot / ".venv", slot):
        win_sp = base / "Lib" / "site-packages"
        if win_sp.is_dir():
            dirs.append(win_sp)
        lib_dir = base / "lib"
        if lib_dir.is_dir():
            try:
                for entry in sorted(lib_dir.iterdir()):
                    sp = entry / "site-packages"
                    if sp.is_dir():
                        dirs.append(sp)
            except OSError:
                continue
    return dirs


def _slot_supports_auto_adopt_request(slot: Path) -> bool:
    """True only when the selected slot's ``agent_bridge.venue_cli`` supports pinned requests.

    Historical builds at the same base package version can pass ``different_build``
    while predating ``--auto-adopt-request``. Inspect the slot's installed
    ``venue_cli.py`` (or ``.pth``-referenced source tree) read-only without
    spawning a child process; fail closed when support cannot be confirmed.
    """
    candidates: list[Path] = []
    for sp in _slot_site_packages_dirs(slot):
        direct = sp / "agent_bridge" / "venue_cli.py"
        if direct.is_file():
            candidates.append(direct)
        try:
            for pth in sorted(sp.glob("*.pth")):
                if not pth.is_file():
                    continue
                for line in pth.read_text(encoding="utf-8", errors="ignore").splitlines():
                    raw = line.strip()
                    if not raw or raw.startswith("#") or raw.startswith("import "):
                        continue
                    target = Path(raw)
                    if not target.is_absolute():
                        target = sp / target
                    cand = target / "agent_bridge" / "venue_cli.py"
                    if cand.is_file():
                        candidates.append(cand)
        except OSError:
            continue
    for venue_cli_path in candidates:
        try:
            if "--auto-adopt-request" in venue_cli_path.read_text(
                encoding="utf-8", errors="ignore",
            ):
                return True
        except OSError:
            continue
    return False


def _verify_complete_slot(
    install_root: Path,
    version: str,
    *,
    platform_name: str | None = None,
) -> tuple[Path | None, Path | None, str | None]:
    """Verify slot completeness, receipt (app-footprint), and interpreter."""
    plat = platform_name or sys.platform
    is_app = uses_application_install_dir(install_root)
    allow_short = not (plat == "win32" and is_app)
    slot = _resolve_slot_dir(install_root, version, allow_short_slot=allow_short)
    if slot is None or not _is_ordinary_dir(slot):
        return None, None, "slot_missing_or_invalid"

    complete_path = slot / ".install-complete.json"
    if not _is_ordinary_file(complete_path):
        return None, None, "slot_incomplete"
    try:
        if complete_path.stat().st_size > _MAX_CONTROL_BYTES:
            return None, None, "slot_incomplete"
        raw_complete = complete_path.read_text(encoding="utf-8")
        if _COMPLETE_RE.fullmatch(raw_complete) is None:
            return None, None, "slot_incomplete"
        parsed_complete = json.loads(raw_complete)
        if not isinstance(parsed_complete, dict) or parsed_complete.get("version") != version:
            return None, None, "slot_incomplete"
    except (OSError, UnicodeError, ValueError):
        return None, None, "slot_incomplete"

    if is_app:
        receipt_path = slot / "install-success.json"
        if not _is_ordinary_file(receipt_path):
            return None, None, "install_receipt_missing"
        try:
            if receipt_path.stat().st_size > _MAX_RECEIPT_BYTES:
                return None, None, "install_receipt_invalid"
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if (
                not isinstance(receipt, dict)
                or receipt.get("state") != "installed"
                or receipt.get("version") != version
            ):
                return None, None, "install_receipt_invalid"
        except (OSError, UnicodeError, ValueError):
            return None, None, "install_receipt_invalid"

    rel_py = ("Scripts", "python.exe") if plat == "win32" else ("bin", "python")
    candidates = (slot.joinpath(".venv", *rel_py), slot.joinpath(*rel_py))
    slot_python: Path | None = None
    for candidate in candidates:
        if plat == "win32":
            if _is_ordinary_file(candidate):
                slot_python = candidate
                break
        else:
            if candidate.is_file():
                try:
                    if not stat.S_ISDIR(candidate.stat().st_mode):
                        slot_python = candidate
                        break
                except OSError:
                    continue
    if slot_python is None:
        return None, None, "slot_interpreter_missing"
    if not _slot_supports_auto_adopt_request(slot):
        return None, None, "target_slot_unsupported"
    return slot, slot_python, None


def _check_host_guards(
    install_root: Path,
    config_root: Path,
    *,
    platform_name: str | None = None,
    check_lock: bool = True,
    check_breadcrumb: bool = True,
) -> tuple[str, str] | None:
    """Return ``(state, reason)`` if any host/installer guard blocks cutover."""
    plat = platform_name or sys.platform
    is_app = uses_application_install_dir(install_root)
    suite_root = _suite_root_for(install_root)

    if is_app and suite_root is not None:
        selector = _read_footprint_selector(suite_root)
        if plat == "win32":
            if selector != "new":
                return "blocked", "footprint_not_new"
        elif selector not in ("new", "absent"):
            return "blocked", "footprint_not_new"

    maint_dirs: list[Path] = []
    for candidate in (suite_root, install_root, config_root):
        if candidate is not None and candidate not in maint_dirs:
            maint_dirs.append(candidate)
    for directory in maint_dirs:
        if _maintenance_blocks(directory):
            return "blocked", "maintenance_active"

    fence_dirs: list[Path] = []
    for candidate in (suite_root, install_root):
        if candidate is not None and candidate not in fence_dirs:
            fence_dirs.append(candidate)
    for directory in fence_dirs:
        if _footprint_fence_blocks(directory):
            return "blocked", "footprint_migration_fence"

    for marker_dir in (install_root, config_root):
        if os.path.lexists(marker_dir / "update-in-progress"):
            return "deferred", "update_in_progress"

    if check_breadcrumb and os.path.lexists(breadcrumb.breadcrumb_path(config_root)):
        return "deferred", "retained_cutover_breadcrumb"

    if check_lock and cutover_lock.lock_path(config_root).exists():
        probe = cutover_lock.CutoverLock(config_root)
        try:
            probe.acquire(timeout=0.0)
        except cutover_lock.CutoverLockedError:
            return "deferred", "cutover_lock_held"
        except OSError:
            return "deferred", "cutover_lock_unreadable"
        else:
            probe.release()

    return None


def evaluate_auto_adopt_candidate(
    *,
    running_version: str | None = None,
    install_root: Path | None = None,
    config_root: Path | None = None,
    my_pid: int | None = None,
    platform_name: str | None = None,
) -> AutoAdoptEvaluation:
    """Evaluate all synchronous fail-closed pre-conditions for auto-adoption."""
    plat = platform_name or sys.platform
    pid = os.getpid() if my_pid is None else my_pid
    current_ver = __version__ if running_version is None else running_version

    # 1. Root guard FIRST before touching routing or config files.
    root = _resolve_inspection_root(install_root)
    if root is None or not _is_ordinary_dir(root):
        return AutoAdoptEvaluation("idle", "install_root_unavailable")

    cfg_root = Path(config_dir()) if config_root is None else config_root
    if not _is_ordinary_dir(cfg_root):
        return AutoAdoptEvaluation("deferred", "config_root_unavailable")

    # 2. Live routing table ownership check (also admits promoted --passive).
    try:
        table = routing.read_table(cfg_root, strict=True)
    except Exception:
        return AutoAdoptEvaluation("deferred", "routing_table_unreadable")
    if not isinstance(table, dict):
        return AutoAdoptEvaluation("idle", "not_active_owner")
    active = table.get("active")
    if active_route_is_forward(active):
        return AutoAdoptEvaluation("deferred", "forwarded_route")
    if not isinstance(active, dict) or active.get("pid") != pid:
        return AutoAdoptEvaluation("idle", "not_active_owner")
    generation = active.get("generation")
    recorded_start = active.get("process_start_time")
    if (
        type(generation) is not int
        or generation <= 0
        or not isinstance(recorded_start, str)
        or not recorded_start
    ):
        return AutoAdoptEvaluation("deferred", "incumbent_identity_unverified")
    try:
        actual_start = diagnostics.process_start_time(pid)
    except Exception:
        actual_start = None
    if not actual_start or actual_start != recorded_start:
        return AutoAdoptEvaluation("deferred", "incumbent_identity_unverified")

    # 3. Strict current-version selector and version relation check.
    selected_ver, selector_err = _read_strict_current_version(root)
    if selector_err is not None or selected_ver is None:
        state = "idle" if selector_err == "no_selected_version" else "blocked"
        return AutoAdoptEvaluation(state, selector_err)

    relation = _compare_versions(current_ver, selected_ver)
    if relation == "current":
        return AutoAdoptEvaluation("idle", "current", target_version=selected_ver)
    if relation == "newer":
        return AutoAdoptEvaluation(
            "deferred", "serving_newer_than_selected", target_version=selected_ver,
        )
    if relation == "profile_unconfirmed":
        return AutoAdoptEvaluation("deferred", "profile_unconfirmed", target_version=selected_ver)
    if relation not in ("older", "different_build"):
        return AutoAdoptEvaluation("deferred", "version_incomparable", target_version=selected_ver)

    if _executing_in_selected_slot(root, selected_ver):
        return AutoAdoptEvaluation(
            "idle", "executing_in_selected_slot", target_version=selected_ver,
        )

    # 4. Host / installer / lock / breadcrumb guards.
    if os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip():
        return AutoAdoptEvaluation(
            "deferred", "context_governed_install", target_version=selected_ver,
        )
    blocked = _check_host_guards(
        root, cfg_root, platform_name=plat, check_lock=True, check_breadcrumb=True,
    )
    if blocked is not None:
        return AutoAdoptEvaluation(blocked[0], blocked[1], target_version=selected_ver)

    # 5. Strict complete-slot + receipt + non-reparse interpreter check.
    slot_dir, slot_python, slot_err = _verify_complete_slot(root, selected_ver, platform_name=plat)
    if slot_err is not None or slot_dir is None or slot_python is None:
        return AutoAdoptEvaluation("deferred", slot_err, target_version=selected_ver)

    return AutoAdoptEvaluation(
        state="ready",
        reason=None,
        target_version=selected_ver,
        plan=AutoAdoptPlan(
            install_root=root.resolve(),
            config_root=cfg_root.resolve(),
            target_version=selected_ver,
            slot_dir=slot_dir.resolve(),
            # Preserve the slot venv entry-point path without resolving POSIX
            # symlinks (which would collapse `.venv/bin/python` to base Python).
            slot_python=Path(os.path.abspath(slot_python)),
            incumbent_pid=pid,
            incumbent_process_start_time=actual_start,
            incumbent_generation=generation,
            incumbent_version=current_ver,
        ),
    )


def revalidate_auto_adopt_request(
    req: dict[str, Any],
    *,
    running_version: str,
    install_root: Path,
    config_root: Path,
    check_breadcrumb: bool = True,
    platform_name: str | None = None,
) -> tuple[bool, str | None]:
    """Revalidate pinned selection & forward-admission guards inside the helper."""
    plat = platform_name or sys.platform
    if normalized_path(install_root) != normalized_path(Path(req["install_root"])):
        return False, "install_root_mismatch"
    if normalized_path(config_root) != normalized_path(Path(req["config_root"])):
        return False, "config_root_mismatch"
    target_version = str(req["target_version"])
    if _compare_versions(running_version, target_version) != "current":
        return False, "helper_version_mismatch"
    if not _executing_in_selected_slot(install_root, target_version):
        return False, "helper_not_in_selected_slot"
    selected_ver, selector_err = _read_strict_current_version(install_root)
    if selector_err is not None or selected_ver != target_version:
        return False, "selection_changed"
    blocked = _check_host_guards(
        install_root,
        config_root,
        platform_name=plat,
        check_lock=False,
        check_breadcrumb=check_breadcrumb,
    )
    if blocked is not None:
        return False, blocked[1]
    slot_dir, _slot_python, slot_err = _verify_complete_slot(
        install_root, target_version, platform_name=plat,
    )
    if slot_err is not None or slot_dir is None:
        return False, slot_err or "slot_invalid"
    if normalized_path(slot_dir.resolve()) != normalized_path(Path(req["expected_slot_dir"])):
        return False, "slot_dir_changed"
    return True, None


def _build_child_env(plan: AutoAdoptPlan) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in _SCRUBBED_PYTHON_ENV
    }
    # Do not pass stale incumbent installation-context receipts across slots.
    env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    env[INSTALL_DIR_ENV] = str(plan.install_root)
    env[CONFIG_DIR_ENV] = str(plan.config_root)
    env["AGENT_RT_ROOT"] = str(plan.install_root)
    env["PYTHONUTF8"] = "1"
    return env


def _spawn_error_is_settled_no_effect(exc: BaseException) -> bool:
    """True when a spawn error proves no detached helper survived past admission."""
    process_created = getattr(exc, "process_created", None)
    if process_created is False:
        return True
    return (
        process_created is True
        and getattr(exc, "cleanup_confirmed", None) is True
        and getattr(exc, "admission_sent", None) is False
    )


def spawn_auto_adopt_reconcile(
    plan: AutoAdoptPlan,
    *,
    attempt_id: str,
    settings: AutoAdoptSettings,
) -> Any:
    """Spawn the selected slot's Python detached to run guarded cutover."""
    try:
        request_path = write_auto_adopt_request(plan, attempt_id=attempt_id)
    except Exception as exc:
        raise PreSpawnError(f"failed to write auto-adopt request: {exc}") from exc
    argv = [
        str(plan.slot_python),
        "-I",
        "-B",
        "-X",
        "utf8",
        "-m",
        "agent_bridge",
        "deploy",
        "--reconcile-serving",
        "--json",
        "--health-timeout",
        str(int(settings.health_timeout_seconds)),
        "--drain-timeout",
        str(int(settings.drain_timeout_seconds)),
        "--auto-adopt-request",
        str(request_path),
    ]
    child_env = _build_child_env(plan)
    from .service_process_cli import _launch_bridge_daemon

    try:
        return _launch_bridge_daemon(
            argv,
            display="agent-bridge auto-adopt deploy",
            contained_last_resort=False,
            root_dir=plan.install_root,
            env=child_env,
            log_path=plan.install_root / "agent-bridge-auto-adopt.log",
            stderr_log_path=plan.install_root / "agent-bridge-auto-adopt-err.log",
        )
    except Exception as exc:
        # Retain the request file whenever a detached helper may still be alive
        # so it can read and clean up its own claimed request.
        if _spawn_error_is_settled_no_effect(exc):
            try:
                request_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


async def _governance_blocks_auto_adopt(governance: LoopGovernance | None) -> bool:
    if governance is None:
        return False
    result = await asyncio.to_thread(governance.recheck, "pre-mutation:auto-adopt")
    if result is None:
        return False
    return bool(result.get("status") != "ready")


async def run_auto_adopt_loop(
    app: FastAPI,
    governance: LoopGovernance | None,
    *,
    settings: AutoAdoptSettings | None = None,
) -> None:
    """Background watcher inside the active primary Bridge daemon."""
    cfg = auto_adopt_settings() if settings is None else settings
    status = getattr(app.state, "auto_adopt_status", None)
    if not isinstance(status, dict):
        status = default_auto_adopt_status(enabled=cfg.enabled)
        app.state.auto_adopt_status = status
    if not cfg.enabled:
        status.update(enabled=False, state="disabled", last_reason="disabled")
        return

    active_proc: Any | None = None
    active_attempt_id: str | None = None
    active_target_version: str | None = None
    active_config_root: Path | None = None
    backoff_target: str | None = None
    failure_count = 0
    next_allowed_monotonic = 0.0
    uncertain_blocked = False

    try:
        await asyncio.sleep(cfg.initial_delay_seconds)
        while not getattr(app.state, "shutting_down", False):
            try:
                server = getattr(app.state, "uvicorn_server", None)
                if getattr(server, "should_exit", False):
                    return

                # 1. Single-flight in-flight tracking: never launch a second
                # helper while a prior launch is running or uncertain.
                if uncertain_blocked:
                    status.update(
                        state="blocked",
                        last_reason="spawn_outcome_uncertain",
                        next_attempt_at=None,
                    )
                    await asyncio.sleep(cfg.poll_seconds)
                    continue

                if active_proc is not None:
                    rc = await asyncio.to_thread(active_proc.poll)
                    if rc is None:
                        status.update(
                            state="in_progress",
                            target_version=active_target_version,
                            last_reason="cutover_in_progress",
                            next_attempt_at=None,
                        )
                        await asyncio.sleep(min(0.5, cfg.poll_seconds))
                        continue
                    # Child exited while we are still alive.
                    completed_outcome = (
                        await asyncio.to_thread(read_last_auto_adopt_outcome, active_config_root)
                        if active_config_root is not None
                        else None
                    )
                    matched_outcome = (
                        completed_outcome
                        if isinstance(completed_outcome, dict)
                        and completed_outcome.get("attempt_id") == active_attempt_id
                        else None
                    )
                    target = active_target_version
                    active_proc = None
                    active_attempt_id = None
                    active_target_version = None
                    active_config_root = None

                    if (
                        matched_outcome is not None
                        and matched_outcome.get("outcome") == "deferred"
                    ):
                        outcome_label = "deferred"
                        reason = str(matched_outcome.get("reason") or "helper_deferred")
                    elif rc == 0:
                        outcome_label = "not_adopted"
                        reason = "helper_exited_without_replacing_incumbent"
                    else:
                        rolled_back = (
                            isinstance(matched_outcome, dict)
                            and bool(matched_outcome.get("rolled_back"))
                        )
                        outcome_label = "rolled_back" if rolled_back else "failed"
                        reason = (
                            str(matched_outcome.get("reason"))
                            if isinstance(matched_outcome, dict) and matched_outcome.get("reason")
                            else f"helper_exit_{rc}"
                        )
                    if target == backoff_target:
                        failure_count += 1
                    else:
                        backoff_target = target
                        failure_count = 1
                    delay = min(
                        cfg.backoff_max_seconds,
                        cfg.backoff_base_seconds * (2 ** max(0, failure_count - 1)),
                    )
                    next_allowed_monotonic = time.monotonic() + delay
                    next_iso = _utc_iso(time.time() + delay)
                    status.update(
                        state="backoff",
                        target_version=target,
                        last_outcome=outcome_label,
                        last_reason=reason,
                        next_attempt_at=next_iso,
                    )
                    log.warning(
                        "Auto-adopt attempt for %s settled without replacing incumbent "
                        "(rc=%s outcome=%s reason=%s); backing off %.1fs",
                        target, rc, outcome_label, reason, delay,
                    )
                    await asyncio.sleep(min(cfg.poll_seconds, delay))
                    continue

                # 2. Live daemon readiness / draining gate.
                mgr = getattr(app.state, "session_manager", None)
                if not getattr(app.state, "ready", False):
                    status.update(
                        state="idle", last_reason="daemon_not_ready", next_attempt_at=None,
                    )
                    await asyncio.sleep(cfg.poll_seconds)
                    continue
                if mgr is not None and bool(getattr(mgr, "is_draining", False)):
                    status.update(
                        state="deferred", last_reason="daemon_draining", next_attempt_at=None,
                    )
                    await asyncio.sleep(cfg.poll_seconds)
                    continue

                # 3. Fail-closed filesystem, routing, slot & host guards off-loop.
                evaluation = await asyncio.to_thread(evaluate_auto_adopt_candidate)
                if evaluation.state != "ready" or evaluation.plan is None:
                    # Clear settled backoff once the installed selection converges.
                    if evaluation.reason in (
                        "current",
                        "no_selected_version",
                        "executing_in_selected_slot",
                    ):
                        backoff_target = None
                        failure_count = 0
                        next_allowed_monotonic = 0.0
                    status.update(
                        state=evaluation.state,
                        target_version=evaluation.target_version,
                        last_reason=evaluation.reason,
                        next_attempt_at=None,
                    )
                    await asyncio.sleep(cfg.poll_seconds)
                    continue

                plan = evaluation.plan

                # 4. LoopGovernance check off-loop.
                if await _governance_blocks_auto_adopt(governance):
                    status.update(
                        state="deferred",
                        target_version=plan.target_version,
                        last_reason="governance_backoff",
                        next_attempt_at=None,
                    )
                    await asyncio.sleep(cfg.poll_seconds)
                    continue

                # 5. Per-target settled backoff (new target resets settled backoff).
                if backoff_target != plan.target_version:
                    backoff_target = plan.target_version
                    failure_count = 0
                    next_allowed_monotonic = 0.0
                now_mono = time.monotonic()
                if now_mono < next_allowed_monotonic:
                    remaining = next_allowed_monotonic - now_mono
                    status.update(
                        state="backoff",
                        target_version=plan.target_version,
                        next_attempt_at=_utc_iso(time.time() + remaining),
                    )
                    await asyncio.sleep(min(cfg.poll_seconds, remaining))
                    continue

                # 6. Initiate detached slot-Python cutover pinned to this selection + incumbent.
                attempt_id = uuid.uuid4().hex
                attempt_at = _utc_iso()
                status["attempt_count"] = int(status.get("attempt_count", 0)) + 1
                status.update(
                    state="in_progress",
                    target_version=plan.target_version,
                    last_attempt_at=attempt_at,
                    last_outcome="initiated",
                    last_reason="cutover_initiated",
                    next_attempt_at=None,
                )
                log.info(
                    "Initiating automatic graceful adoption: %s -> %s "
                    "(attempt=%d attempt_id=%s slot=%s)",
                    plan.incumbent_version,
                    plan.target_version,
                    status["attempt_count"],
                    attempt_id,
                    plan.slot_dir,
                )
                try:
                    proc = await asyncio.to_thread(
                        spawn_auto_adopt_reconcile,
                        plan,
                        attempt_id=attempt_id,
                        settings=cfg,
                    )
                except Exception as exc:
                    if not _spawn_error_is_settled_no_effect(exc):
                        uncertain_blocked = True
                        status.update(
                            state="blocked",
                            target_version=plan.target_version,
                            last_outcome="spawn_uncertain",
                            last_reason="spawn_outcome_uncertain",
                            next_attempt_at=None,
                        )
                        log.error(
                            "Auto-adopt spawn outcome uncertain for %s; "
                            "blocking further attempts: %s",
                            plan.target_version, exc,
                        )
                    else:
                        failure_count += 1
                        delay = min(
                            cfg.backoff_max_seconds,
                            cfg.backoff_base_seconds * (2 ** max(0, failure_count - 1)),
                        )
                        next_allowed_monotonic = time.monotonic() + delay
                        status.update(
                            state="backoff",
                            target_version=plan.target_version,
                            last_outcome="spawn_failed",
                            last_reason=f"spawn_failed:{type(exc).__name__}",
                            next_attempt_at=_utc_iso(time.time() + delay),
                        )
                        log.warning(
                            "Auto-adopt spawn refused for %s (%s); backing off %.1fs",
                            plan.target_version, exc, delay,
                        )
                    await asyncio.sleep(cfg.poll_seconds)
                    continue

                active_proc = proc
                active_attempt_id = attempt_id
                active_target_version = plan.target_version
                active_config_root = plan.config_root
                await asyncio.sleep(min(0.5, cfg.poll_seconds))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Auto-adopt tick failed; retrying later", exc_info=True)
                status.update(
                    state="deferred",
                    last_reason=f"tick_error:{type(exc).__name__}",
                )
                await asyncio.sleep(cfg.poll_seconds)
    except asyncio.CancelledError:
        # Never terminate an in-flight detached helper on shutdown: during a
        # successful cutover, that helper is the process retiring us.
        return

