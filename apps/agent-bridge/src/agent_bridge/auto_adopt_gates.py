"""Fail-closed pre-conditions, slot checks, and request/outcome I/O for auto-adopt."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
from .install_paths import (
    normalized_path,
    uses_application_install_dir,
    uses_legacy_install_dir,
)
from .routing_state import active_route_is_forward

log = logging.getLogger("agent-bridge")

_MAX_CONTROL_BYTES = 16 * 1024
_MAX_OUTCOME_BYTES = 16 * 1024
_REQUEST_PREFIX = "auto-adopt-request-"
_REQUEST_FILENAME_RE = re.compile(r"^auto-adopt-request-[0-9a-f]{32}\.json$")
_LAST_OUTCOME_FILENAME = "auto-adopt-last.json"
_FENCE_DIGITS_RE = re.compile(r"^\d+$")
_RUNTIME_GEN_RE = re.compile(r"^[0-9a-f]{32}$")
_RUNTIME_IDENTITY_RE = re.compile(r"^[0-9a-f]{32}:[0-9a-f]{64}$")
_ALLOWED_OUTCOME_REASONS = frozenset({
    "cutover_lock_held",
    "cutover_failed",
    "credential_relay_unavailable",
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
    "runtime_identity_changed",
    "selection_changed",
    "slot_dir_changed",
    "slot_incomplete",
    "slot_interpreter_missing",
    "slot_invalid",
    "slot_missing_or_invalid",
    "slot_retention_bootstrap_missing",
    "spawn_recovered_after_exit",
    "target_slot_unsupported",
    "update_in_progress",
    "retained_cutover_breadcrumb",
    "relation_current",
    "relation_newer",
    "relation_profile_unconfirmed",
    "relation_incomparable",
    "relation_different",
})


@dataclass(frozen=True)
class AutoAdoptPlan:
    install_root: Path
    config_root: Path
    target_version: str
    slot_dir: Path
    slot_python: Path
    runtime_launcher: Path
    runtime_identity: str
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
        "expected_runtime_launcher": str(plan.runtime_launcher.resolve()),
        "expected_runtime_identity": plan.runtime_identity,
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
        "expected_runtime_launcher",
        "expected_runtime_identity",
        "incumbent_process_start_time",
        "incumbent_version",
    ):
        val = parsed.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"auto-adopt request missing {key}")
    if _RUNTIME_IDENTITY_RE.fullmatch(parsed["expected_runtime_identity"]) is None:
        raise ValueError("auto-adopt request invalid expected_runtime_identity")
    for key in ("incumbent_pid", "incumbent_generation"):
        val = parsed.get(key)
        if type(val) is not int or val <= 0:
            raise ValueError(f"auto-adopt request invalid {key}")
    for key in ("install_root", "config_root", "expected_slot_dir", "expected_runtime_launcher"):
        if not Path(parsed[key]).is_absolute():
            raise ValueError(f"auto-adopt request {key} must be absolute")
    return parsed


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        return bool(diagnostics._pid_alive(pid))
    except Exception:
        # Fail closed: never call os.kill(pid, 0) on Windows (TerminateProcess).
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
    if not isinstance(parsed, dict) or parsed.get("version") != 1:
        return True
    status = parsed.get("status")
    schema = parsed.get("schema")
    if status == "active" or schema == "copilot-extensions.installation-maintenance":
        return True
    return status not in ("complete", "completed", "inactive", "cleared")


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
    return current_ts < expiry and _pid_alive(owner_pid)


def _update_marker_blocks(directory: Path, *, now: float | None = None) -> bool:
    """Honor the single-epoch-expiry ``update-in-progress`` contract (fail-closed on malformed)."""
    marker = directory / "update-in-progress"
    if not os.path.lexists(marker):
        return False
    if not _is_ordinary_file(marker):
        return True
    try:
        if marker.stat().st_size > 256:
            return True
        raw = marker.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        return True
    if not _FENCE_DIGITS_RE.fullmatch(raw):
        return True
    expiry = int(raw)
    current_ts = time.time() if now is None else now
    return current_ts < expiry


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
    """True only when the selected slot's ``agent_bridge.venue_cli`` supports pinned requests."""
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


def _resolve_retention_bootstrap(slot: Path) -> tuple[Path | None, str | None, str | None]:
    """Verify immutable slot-local ``.runtime-bootstrap`` and compute its build identity."""
    bootstrap = slot / ".runtime-bootstrap"
    launcher = bootstrap / "runtime_launcher.py"
    vr_helper = bootstrap / "versioned_runtime.py"
    gen_file = bootstrap / "runtime-generation"
    complete_path = slot / ".install-complete.json"
    if (
        not _is_ordinary_dir(bootstrap)
        or not _is_ordinary_file(launcher)
        or not _is_ordinary_file(vr_helper)
        or not _is_ordinary_file(gen_file)
        or not _is_ordinary_file(complete_path)
    ):
        return None, None, "slot_retention_bootstrap_missing"
    try:
        if bootstrap.resolve() != slot.resolve() / ".runtime-bootstrap":
            return None, None, "slot_retention_bootstrap_missing"
        if gen_file.stat().st_size > 64 or complete_path.stat().st_size > 65536:
            return None, None, "slot_retention_bootstrap_missing"
        generation = gen_file.read_bytes().decode("ascii").strip()
        if _RUNTIME_GEN_RE.fullmatch(generation) is None:
            return None, None, "slot_retention_bootstrap_missing"
        complete_bytes = complete_path.read_bytes()
        parsed = json.loads(complete_bytes.decode("utf-8"))
        if (
            not isinstance(parsed, dict)
            or not isinstance(parsed.get("payload_hash"), str)
            or not parsed["payload_hash"]
        ):
            return None, None, "slot_retention_bootstrap_missing"
        identity = f"{generation}:{hashlib.sha256(complete_bytes).hexdigest()}"
    except (OSError, UnicodeError, ValueError):
        return None, None, "slot_retention_bootstrap_missing"
    return launcher.resolve(), identity, None


_SLOT_EVIDENCE_CACHE: dict[
    tuple[str, int, int, int, int, int, int],
    tuple[Path | None, str | None, str | None],
] = {}
_SLOT_EVIDENCE_CACHE_MAX = 16


def _stat_sig(path: Path) -> tuple[int, int]:
    try:
        st = path.lstat()
        return int(st.st_mtime_ns), int(st.st_size)
    except OSError:
        return (-1, -1)


def peek_selected_version(install_root: Path | None = None) -> tuple[bool, str | None]:
    """Cheap O(1) read of ``current-version`` without scanning slot files."""
    root = _resolve_inspection_root(install_root)
    if root is None or not _is_ordinary_dir(root):
        return False, None
    selected, err = _read_strict_current_version(root)
    if err is not None:
        return True, None
    return True, selected


def _verify_complete_slot(
    install_root: Path,
    version: str,
    *,
    platform_name: str | None = None,
    use_cache: bool = True,
) -> tuple[Path | None, Path | None, Path | None, str | None, str | None]:
    """Verify slot completeness, receipt, interpreter, capability, and retention bootstrap."""
    plat = platform_name or sys.platform
    is_app = uses_application_install_dir(install_root)
    allow_short = not (plat == "win32" and is_app)
    slot = _resolve_slot_dir(install_root, version, allow_short_slot=allow_short)
    if slot is None or not _is_ordinary_dir(slot):
        return None, None, None, None, "slot_missing_or_invalid"

    complete_path = slot / ".install-complete.json"
    if not _is_ordinary_file(complete_path):
        return None, None, None, None, "slot_incomplete"
    try:
        if complete_path.stat().st_size > _MAX_CONTROL_BYTES:
            return None, None, None, None, "slot_incomplete"
        raw_complete = complete_path.read_text(encoding="utf-8")
        if _COMPLETE_RE.fullmatch(raw_complete) is None:
            return None, None, None, None, "slot_incomplete"
        parsed_complete = json.loads(raw_complete)
        if not isinstance(parsed_complete, dict) or parsed_complete.get("version") != version:
            return None, None, None, None, "slot_incomplete"
    except (OSError, UnicodeError, ValueError):
        return None, None, None, None, "slot_incomplete"

    if is_app:
        receipt_path = slot / "install-success.json"
        if not _is_ordinary_file(receipt_path):
            return None, None, None, None, "install_receipt_missing"
        try:
            if receipt_path.stat().st_size > _MAX_RECEIPT_BYTES:
                return None, None, None, None, "install_receipt_invalid"
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if (
                not isinstance(receipt, dict)
                or receipt.get("state") != "installed"
                or receipt.get("version") != version
            ):
                return None, None, None, None, "install_receipt_invalid"
        except (OSError, UnicodeError, ValueError):
            return None, None, None, None, "install_receipt_invalid"

    rel_py = ("Scripts", "python.exe") if plat == "win32" else ("bin", "python")
    candidates = (slot.joinpath(".venv", *rel_py), slot.joinpath(*rel_py))
    slot_python: Path | None = None
    for candidate in candidates:
        if plat == "win32":
            if _is_ordinary_file(candidate):
                slot_python = candidate
                break
        elif candidate.is_file():
            try:
                if not stat.S_ISDIR(candidate.stat().st_mode):
                    slot_python = candidate
                    break
            except OSError:
                continue
    if slot_python is None:
        return None, None, None, None, "slot_interpreter_missing"

    cache_key = (
        normalized_path(slot),
        *_stat_sig(complete_path),
        *_stat_sig(slot / "install-success.json"),
        *_stat_sig(slot / ".runtime-bootstrap" / "runtime-generation"),
    )
    if use_cache and cache_key in _SLOT_EVIDENCE_CACHE:
        cached_launcher, cached_id, cached_err = _SLOT_EVIDENCE_CACHE[cache_key]
        if cached_err is not None or cached_launcher is None or cached_id is None:
            return None, None, None, None, cached_err or "slot_invalid"
        return slot, slot_python, cached_launcher, cached_id, None

    if not _slot_supports_auto_adopt_request(slot):
        result_tuple: tuple[Path | None, str | None, str | None] = (
            None, None, "target_slot_unsupported",
        )
    else:
        launcher, runtime_id, boot_err = _resolve_retention_bootstrap(slot)
        if boot_err is not None or launcher is None or runtime_id is None:
            result_tuple = (None, None, boot_err or "slot_retention_bootstrap_missing")
        else:
            result_tuple = (launcher, runtime_id, None)

    if use_cache:
        if len(_SLOT_EVIDENCE_CACHE) >= _SLOT_EVIDENCE_CACHE_MAX:
            _SLOT_EVIDENCE_CACHE.clear()
        _SLOT_EVIDENCE_CACHE[cache_key] = result_tuple

    res_launcher, res_id, res_err = result_tuple
    if res_err is not None or res_launcher is None or res_id is None:
        return None, None, None, None, res_err or "slot_invalid"
    return slot, slot_python, res_launcher, res_id, None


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
        if _update_marker_blocks(marker_dir):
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

    root = _resolve_inspection_root(install_root)
    if root is None or not _is_ordinary_dir(root):
        return AutoAdoptEvaluation("idle", "install_root_unavailable")

    cfg_root = Path(config_dir()) if config_root is None else config_root
    if not _is_ordinary_dir(cfg_root):
        return AutoAdoptEvaluation("deferred", "config_root_unavailable")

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

    if os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip():
        return AutoAdoptEvaluation(
            "deferred", "context_governed_install", target_version=selected_ver,
        )
    blocked = _check_host_guards(
        root, cfg_root, platform_name=plat, check_lock=True, check_breadcrumb=True,
    )
    if blocked is not None:
        return AutoAdoptEvaluation(blocked[0], blocked[1], target_version=selected_ver)

    slot_dir, slot_python, launcher, runtime_id, slot_err = _verify_complete_slot(
        root, selected_ver, platform_name=plat,
    )
    if (
        slot_err is not None
        or slot_dir is None
        or slot_python is None
        or launcher is None
        or runtime_id is None
    ):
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
            slot_python=Path(os.path.abspath(slot_python)),
            runtime_launcher=launcher,
            runtime_identity=runtime_id,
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
    slot_dir, _slot_python, launcher, runtime_id, slot_err = _verify_complete_slot(
        install_root, target_version, platform_name=plat, use_cache=False,
    )
    if slot_err is not None or slot_dir is None or launcher is None or runtime_id is None:
        return False, slot_err or "slot_invalid"
    if normalized_path(slot_dir.resolve()) != normalized_path(Path(req["expected_slot_dir"])):
        return False, "slot_dir_changed"
    if normalized_path(launcher.resolve()) != normalized_path(
        Path(req["expected_runtime_launcher"])
    ) or runtime_id != str(req["expected_runtime_identity"]):
        return False, "runtime_identity_changed"
    return True, None


def check_auto_adopt_selection_fast(install_root: Path, target_version: str) -> str | None:
    """Bounded O(1) selector check safe to run under the shared routing lock."""
    selected_ver, selector_err = _read_strict_current_version(install_root)
    if selector_err is not None or selected_ver != target_version:
        return selector_err or "selection_changed"
    return None
