"""Optional automatic ownership policy and enrollment's execution barrier."""

from __future__ import annotations

import json
import importlib
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from single_instance_lease.operation import OperationLock

from ._directory import create_queue_directory

if TYPE_CHECKING:
    from .core import RequestSpec

QUEUED_AUTOMATIC_OWNERSHIP_CAPABILITY = "queued-automatic-ownership/v1"
SCHEMA = "copilot-extensions.automatic-updates"
POLICY_NAME = "automatic-updates.json"
Owner = Literal["disabled", "manager", "external"]


class PolicyError(RuntimeError):
    """Invalid consent or a conflicting update owner."""


@dataclass(frozen=True)
class Policy:
    schema: str = SCHEMA
    version: int = 1
    owner: Owner = "disabled"
    provenance: str = "default"
    user_disabled: bool = False
    interval_seconds: int = 3600
    project: str | None = None
    external_controller: str | None = None


def validate(data: object) -> Policy:
    if not isinstance(data, dict) or set(data) != set(Policy.__dataclass_fields__):
        raise PolicyError("automatic update policy has missing or unknown fields")
    if data["schema"] != SCHEMA or type(data["version"]) is not int or data["version"] != 1:
        raise PolicyError("unsupported automatic update policy schema/version")
    if data["owner"] not in ("disabled", "manager", "external"):
        raise PolicyError("automatic update owner must be disabled, manager or external")
    if type(data["user_disabled"]) is not bool:
        raise PolicyError("user_disabled must be a boolean")
    if data["user_disabled"] and data["owner"] != "disabled":
        raise PolicyError("explicit user disable conflicts with an enabled owner")
    interval = data["interval_seconds"]
    if type(interval) is not int or not 300 <= interval <= 86400:
        raise PolicyError("interval_seconds must be an integer from 300 to 86400")
    for key in ("provenance", "project", "external_controller"):
        value = data[key]
        optional = key != "provenance"
        if optional and value is None:
            continue
        if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
            raise PolicyError(f"{key} must be a nonempty, single-line string")
    if (data["owner"] == "external") != (data["external_controller"] is not None):
        raise PolicyError("external ownership requires exactly one named controller")
    if data["owner"] == "manager" and data["project"] is None:
        raise PolicyError("Manager automatic updates require an addressed registered project")
    return Policy(**data)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate policy field: {key}")
        result[key] = value
    return result


def read_policy(root: Path) -> Policy | None:
    """Missing is distinct from an explicitly disabled installation."""
    path = root / POLICY_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if path.is_symlink():
            raise PolicyError(f"automatic update policy is a dangling symbolic link: {path}")
        return None
    except (OSError, UnicodeError) as exc:
        raise PolicyError(f"cannot read automatic update policy: {exc}") from exc
    try:
        return validate(json.loads(text, object_pairs_hook=_unique_object))
    except (ValueError, TypeError) as exc:
        raise PolicyError(f"invalid automatic update policy: {exc}") from exc


def load_policy(root: Path) -> Policy:
    return read_policy(root) or Policy()


def engine_refusal(root: Path) -> str | None:
    """Raw automatic engine work cannot stand in for an enrolled owner."""
    try:
        policy = read_policy(root)
    except PolicyError as exc:
        return f"automatic-update ownership unavailable: {exc}; nothing ran"
    if policy is None:
        return None
    if policy.owner == "disabled":
        return "automatic suite updates are explicitly disabled; nothing ran"
    return (
        f"automatic suite updates belong to the {policy.owner} owner; "
        "use its canonical update path; nothing ran"
    )


def automatic_update_refusal(spec: RequestSpec) -> str | None:
    """Read applicable automation vetoes; explicit updates never consult them."""
    # Older Manager/engine update requests retained flags without the verb.
    update = spec.argv[:1] == ("update",) or spec.backend in {
        "manager", "engine", "engine-launch-update",
    }
    if not update or "--auto" not in spec.argv:
        return None
    context = dict(spec.context)
    cell = bool(context.get("COPILOT_EXTENSIONS_CONTEXT", "").strip())
    manager_root = context.get("WORKTREE_MANAGER_ROOT")
    if not cell or manager_root or spec.backend == "manager":
        def _resolve_footprint_helpers() -> tuple[Any, Any]:
            try:
                from update_driver.pending_updates import (
                    default_manager_root as _dmr,
                    staged_app_manager_ready as _ready,
                )

                return _dmr, _ready
            except ImportError:
                import os as _os
                import re as _re
                import stat as _stat

                _slot_re = _re.compile(r"[0-9][A-Za-z0-9._+-]*")

                def _ordinary(path: Path, expected: Any) -> None:
                    info = path.lstat()
                    if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                        raise ValueError(f"invalid install footprint selector: {path} must be an ordinary path")

                def _dmr(*, home: Path | None = None, cell: str = "") -> Path:
                    profile_home = Path.home() if home is None else home
                    if cell:
                        return (profile_home / ".worktree-manager").resolve()
                    sel = profile_home / ".copilot-extensions" / "install-footprint"
                    try:
                        _ordinary(sel.parent, _stat.S_ISDIR)
                        _ordinary(sel, _stat.S_ISREG)
                        with sel.open("rb") as stream:
                            if not _stat.S_ISREG(_os.fstat(stream.fileno()).st_mode):
                                raise ValueError(f"install footprint selector must be a regular file: {sel}")
                            val = stream.read(9)
                    except FileNotFoundError:
                        return (profile_home / ".worktree-manager").resolve()
                    if val in (b"new", b"new\n", b"new\r\n"):
                        return (profile_home / ".copilot-extensions" / "apps" / "worktree-manager").resolve()
                    if val in (b"legacy", b"legacy\n", b"legacy\r\n"):
                        return (profile_home / ".worktree-manager").resolve()
                    raise ValueError(f"invalid install footprint selector {sel}: {val!r}")

                def _ready(app_root: Path) -> bool:
                    try:
                        current = app_root / "current-version"
                        _ordinary(app_root.parent, _stat.S_ISDIR)
                        _ordinary(app_root, _stat.S_ISDIR)
                        current_info = current.lstat()
                        if (
                            not _stat.S_ISREG(current_info.st_mode)
                            or current_info.st_nlink != 1
                            or getattr(current_info, "st_file_attributes", 0) & 0x400
                        ):
                            return False
                        with current.open("rb") as stream:
                            fd_info = _os.fstat(stream.fileno())
                            if not _stat.S_ISREG(fd_info.st_mode) or fd_info.st_nlink != 1:
                                return False
                            raw = stream.read(4097)
                        if len(raw) > 4096:
                            return False
                        slot = raw.decode("utf-8-sig").strip()
                        if not slot or not _slot_re.fullmatch(slot) or slot.endswith("."):
                            return False
                        slot_dir = app_root / "versions" / slot
                        _ordinary(app_root / "versions", _stat.S_ISDIR)
                        _ordinary(slot_dir, _stat.S_ISDIR)
                        complete = slot_dir / ".install-complete.json"
                        complete_info = complete.lstat()
                        if (
                            not _stat.S_ISREG(complete_info.st_mode)
                            or complete_info.st_nlink != 1
                            or getattr(complete_info, "st_file_attributes", 0) & 0x400
                        ):
                            return False
                        with complete.open("rb") as stream:
                            fd_info = _os.fstat(stream.fileno())
                            if not _stat.S_ISREG(fd_info.st_mode) or fd_info.st_nlink != 1:
                                return False
                            marker_bytes = stream.read(65537)
                        if len(marker_bytes) > 65536:
                            return False

                        def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                            out: dict[str, Any] = {}
                            for k, v in pairs:
                                if k in out:
                                    raise ValueError(f"duplicate key {k!r}")
                                out[k] = v
                            return out

                        marker = json.loads(marker_bytes.decode("utf-8"), object_pairs_hook=_unique_pairs)
                        allowed = {"version", "completed_at", "pid", "payload_hash"}
                        required = {"version", "completed_at", "pid"}
                        if not (
                            isinstance(marker, dict)
                            and required.issubset(marker)
                            and set(marker).issubset(allowed)
                            and marker.get("version") == slot
                            and isinstance(marker.get("completed_at"), str)
                            and bool(marker["completed_at"])
                            and isinstance(marker.get("pid"), int)
                            and not isinstance(marker.get("pid"), bool)
                            and marker["pid"] >= 0
                            and ("payload_hash" not in marker or isinstance(marker["payload_hash"], str))
                        ):
                            return False
                        uv_lock = slot_dir / "uv.lock"
                        _ordinary(uv_lock, _stat.S_ISREG)
                        venv_dir = slot_dir / ".venv"
                        _ordinary(venv_dir, _stat.S_ISDIR)
                        pyvenv_cfg = venv_dir / "pyvenv.cfg"
                        _ordinary(pyvenv_cfg, _stat.S_ISREG)
                        launchers = (
                            ("worktree-manager.ps1", "worktree-manager.cmd")
                            if _os.name == "nt"
                            else ("worktree-manager.sh",)
                        )
                        for launcher_name in launchers:
                            launcher = slot_dir / launcher_name
                            _ordinary(launcher, _stat.S_ISREG)
                            if _os.name != "nt" and not _os.access(launcher, _os.X_OK):
                                return False
                        subpaths = (
                            ("Scripts/python.exe", "bin/python")
                            if _os.name == "nt"
                            else ("bin/python", "Scripts/python.exe")
                        )
                        for sub in subpaths:
                            candidate = venv_dir / sub
                            if not _os.path.lexists(candidate):
                                continue
                            if _os.name == "nt":
                                if candidate.is_file() and not candidate.is_symlink():
                                    return True
                            else:
                                if candidate.is_file() and _os.access(candidate, _os.X_OK):
                                    return True
                        return False
                    except (OSError, UnicodeError, ValueError):
                        return False

                return _dmr, _ready

        def _check_manager_policy(target_root: Path) -> str | None:
            if spec.backend in {"engine", "engine-launch-update"} and not (
                spec.backend == "engine-launch-update" and "--no-update" in spec.argv
            ):
                refusal = engine_refusal(target_root)
                if refusal is not None:
                    return refusal
            policy_path = target_root / "config.toml"
            try:
                content = policy_path.read_text(encoding="utf-8")
            except FileNotFoundError:
                return None
            try:
                parser = importlib.import_module("tomllib" if sys.version_info >= (3, 11) else "tomli")
                policy = parser.loads(content).get("maintenance", {})
                if (
                    not isinstance(policy, dict) or policy.keys() - {"automatic"}
                    or type(policy.get("automatic", True)) is not bool
                ):
                    raise ValueError("maintenance.automatic must be a boolean")
                if not policy.get("automatic", True):
                    return "Manager maintenance.automatic is false; automatic update not run"
            except (ModuleNotFoundError, ValueError) as error:
                return f"Manager automatic-maintenance policy invalid or unsupported: {error}; nothing ran"
            return None

        try:
            ready_fn = None
            selected_app_footprint = False
            raw_app_root: Path | None = None
            if manager_root:
                root = Path(manager_root).expanduser()
            else:
                default_root_fn, ready_fn = _resolve_footprint_helpers()
                root = default_root_fn(cell="cell" if cell else "")
                if not cell:
                    raw_app_root = Path.home() / ".copilot-extensions" / "apps" / "worktree-manager"
                    try:
                        selected_app_footprint = root == raw_app_root.resolve()
                    except (OSError, RuntimeError):
                        selected_app_footprint = False
            if not root.is_absolute():
                if not spec.cwd or not Path(spec.cwd).is_absolute():
                    return "Manager automatic-maintenance policy requires an absolute request cwd; nothing ran"
                root = Path(spec.cwd) / root
                if not root.is_absolute():
                    return "Manager automatic-maintenance policy root cannot resolve against request cwd; nothing ran"
            root = root.resolve()
            refusal = _check_manager_policy(root)
            if refusal is not None:
                return refusal
            if manager_root and not cell and hasattr(Path, "home"):
                # If an automatic request inferred the app Manager root while selector=new
                # and the profile later rolled back to legacy before execution, reconciliation
                # follows the live selector; also honor the live legacy Manager's opt-out.
                raw_app = Path.home() / ".copilot-extensions" / "apps" / "worktree-manager"
                try:
                    matches_app_default = root == raw_app.resolve()
                except (OSError, RuntimeError):
                    matches_app_default = False
                if matches_app_default:
                    live_default_fn, _ = _resolve_footprint_helpers()
                    live_root = live_default_fn(cell="")
                    if live_root != root:
                        rollback_refusal = _check_manager_policy(live_root)
                        if rollback_refusal is not None:
                            return rollback_refusal
            if not manager_root and not cell and selected_app_footprint:
                # Bootstrap writes install-footprint=new before staging succeeds. If an unpinned
                # automatic request runs while the application Manager does not yet have a
                # completed staged slot at the original (unresolved) app path, also honor the
                # legacy Manager's policy so opt-outs are never bypassed mid-migration.
                # Resolve the legacy path ONLY when the app Manager is not ready, so a broken
                # retired legacy symlink never blocks a ready app-footprint request.
                assert ready_fn is not None and raw_app_root is not None
                if not ready_fn(raw_app_root):
                    legacy_root = (Path.home() / ".worktree-manager").resolve()
                    if root != legacy_root:
                        legacy_refusal = _check_manager_policy(legacy_root)
                        if legacy_refusal is not None:
                            return legacy_refusal
        except (OSError, UnicodeError, RuntimeError, ValueError) as error:
            return f"Manager automatic-maintenance policy unavailable: {error}; nothing ran"
    if cell or (spec.backend == "engine-launch-update" and "--no-update" in spec.argv):
        return None
    override = spec.killswitch_path
    try:
        base = Path.home() / ".copilot-extensions"
        path = Path(override).expanduser() if override else base / "killSwitches" / "bootstrap-killswitch.json"
        path = path.parent.resolve() / path.name
        if not override and not path.exists():
            path = base / "bootstrap-killswitch.json"
        with path.open("rb") as stream:
            data = stream.read(65537)
    except FileNotFoundError:
        return None
    except (OSError, RuntimeError) as error:
        print(f"[bootstrap-killswitch] unreadable state; automatic update allowed: "
              f"{type(error).__name__}", file=sys.stderr)
        return None
    try:
        if len(data) > 65536:
            raise ValueError("state exceeds size limit")
        state = json.loads(data.decode("utf-8-sig"))
        if not isinstance(state, dict) or type(state.get("active")) is not bool:
            raise ValueError("state requires a boolean active field")
    except (UnicodeError, ValueError):
        print("[bootstrap-killswitch] invalid state; automatic update allowed", file=sys.stderr)
        return None
    return "automatic-update KillSwitch active; nothing ran" if state["active"] else None


@contextmanager
def enrollment_custody(*, root: Path | None = None) -> Iterator[None]:
    """Serialize policy publication with the actual queue executor, not its waiter."""
    from .core import _root

    execution_root = _root(root)
    create_queue_directory(execution_root)
    with OperationLock(execution_root / "execution.lock"):
        yield
