"""Coordinate Dispatch route publication with installer publication leases."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import importlib.util
from pathlib import Path
import sys
from typing import Any


@contextmanager
def publication_lease_for(root: Path) -> Iterator[None]:
    """Serialize Dispatch route publication with installer selector rollback."""
    slot = Path(sys.prefix).parent if Path(sys.prefix).name == ".venv" else Path(sys.prefix)
    candidates = (
        slot / "runtime" / "versioned_runtime_leases.py",
        slot / ".runtime-bootstrap" / "versioned_runtime_leases.py",
        root / "scripts" / "versioned_runtime_leases.py",
    )
    leases_path = next((path for path in candidates if path.is_file()), None)
    if leases_path is None:
        yield
        return
    spec = importlib.util.spec_from_file_location("_dispatch_source_start_leases", leases_path)
    if spec is None or spec.loader is None:
        yield
        return
    leases = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(leases)
    with leases._publication_lease(root):
        yield


class LeaseCoordinatedRouting:
    """Wrap zdd.routing publication methods in the root publication lease."""

    def __init__(self, wrapped: Any, verify_selected: Callable[[], Path]) -> None:
        self._wrapped = wrapped
        self._verify_selected = verify_selected

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)

    def publish_active(self, *args: Any, **kwargs: Any) -> Any:
        install_root = self._verify_selected()
        with publication_lease_for(install_root):
            self._verify_selected()
            return self._wrapped.publish_active(*args, **kwargs)

    def publish_active_with_previous_guarded(self, *args: Any, **kwargs: Any) -> Any:
        install_root = self._verify_selected()
        with publication_lease_for(install_root):
            self._verify_selected()
            return self._wrapped.publish_active_with_previous_guarded(*args, **kwargs)


def ordinary_coordinated_routing(wrapped: Any, install_root: Path, version: str) -> LeaseCoordinatedRouting:
    """Wrap *wrapped* so ordinary deploy/cutover checks canonical selection under the lease."""
    def _verify() -> Path:
        matched, effective = ordinary_selection_matches(install_root, version)
        if not matched:
            raise RuntimeError(
                f"coordinator version {version!r} is no longer selected "
                f"(selected={effective!r}); refusing route publication"
            )
        return install_root

    return LeaseCoordinatedRouting(wrapped, _verify)


def _normalized_version(value: str) -> str:
    """Normalize PEP 440 prerelease separators while keeping local suffixes exact."""
    import re

    base, plus, local = value.strip().partition("+")
    normalized = re.sub(r"[-_](?=(?:dev|post)\d+$)", ".", base, flags=re.IGNORECASE)
    normalized = re.sub(r"[-_.](?=(?:rc|a|b)\d+$)", "", normalized, flags=re.IGNORECASE).lower()
    return f"{normalized}+{local}" if plus else normalized


def _executing_slot_version(root: Path, fallback: str) -> str:
    """Return this process's physical ``versions/<slot>`` name under *root*, or *fallback*."""
    slot = Path(sys.prefix).parent if Path(sys.prefix).name == ".venv" else Path(sys.prefix)
    if slot.parent.name == "versions":
        try:
            if slot.parent.parent.samefile(root):
                return slot.name
        except OSError:
            pass
    return fallback


def _slot_is_usable(root: Path, name: str) -> bool:
    import json
    import os

    slot = Path(sys.prefix).parent if Path(sys.prefix).name == ".venv" else Path(sys.prefix)
    for candidate in (
        slot / "runtime" / "versioned_runtime.py",
        slot / ".runtime-bootstrap" / "versioned_runtime.py",
        root / "scripts" / "versioned_runtime.py",
    ):
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location("_dispatch_versioned_runtime_check", candidate)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                try:
                    py = mod.slot_python(root, name)
                    return bool(mod.is_complete(root, name) and py is not None and py.is_file())
                except OSError:
                    return False
    target = root / "versions" / name
    marker = target / ".install-complete.json"
    rel_py = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    has_python = (target / ".venv" / rel_py).is_file() or (target / rel_py).is_file()
    if not target.is_dir() or not marker.is_file() or not has_python:
        return False
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("version") == name
    except (OSError, UnicodeError, ValueError):
        return False


def ordinary_selection_matches(install_root: Path, version: str) -> tuple[bool, str]:
    """Validate running physical slot against canonical selection (including LKG fallback)."""
    selector_path = install_root / "current-version"
    if not selector_path.is_file():
        return True, ""
    try:
        selected = selector_path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        return False, "<unreadable>"
    if not selected:
        return True, ""
    effective = selected
    lkg_path = install_root / "last-known-good"
    if (
        (install_root / "versions").is_dir()
        and not _slot_is_usable(install_root, selected)
        and lkg_path.is_file()
    ):
        try:
            lkg = lkg_path.read_text(encoding="utf-8-sig").strip()
        except (OSError, UnicodeError):
            lkg = ""
        if lkg and _slot_is_usable(install_root, lkg):
            effective = lkg
    running = _executing_slot_version(install_root, version)
    matched = running == effective or _normalized_version(running) == _normalized_version(effective)
    return matched, effective


def confirm_rolled_back_exit_and_settle_breadcrumb(
    routing_root: Path,
    *,
    handles: dict[int, Any],
    expected_active: dict[str, Any] | None,
    lock_timeout: float = 5.0,
) -> bool:
    """Confirm all spawned handles exited, route is unchanged, and owned terminal breadcrumb is cleared."""
    import os
    from zdd import breadcrumb, routing
    from zdd.cutover_lock import CutoverLock, CutoverLockedError

    try:
        all_exited = all(
            callable(getattr(handle, "poll", None)) and handle.poll() is not None
            for handle in handles.values()
        )
        if not all_exited:
            return False
        spawned_pids = {
            getattr(handle, "pid", None) for handle in handles.values()
            if isinstance(getattr(handle, "pid", None), int)
        }
        lock = CutoverLock(routing_root)
        try:
            lock.acquire(timeout=max(0.0, lock_timeout), poll=0.05)
        except CutoverLockedError:
            return False
        try:
            active_now = (routing.read_table(routing_root, strict=True) or {}).get("active")
            if active_now != expected_active:
                return False
            bc = breadcrumb.read_breadcrumb(routing_root)
            if bc is not None:
                if (
                    bc.get("state") not in {"rolled_back", "failed"}
                    or (bc.get("new_pid") is not None and bc.get("new_pid") not in spawned_pids)
                ):
                    return False
                breadcrumb.clear_breadcrumb(routing_root)
            return not os.path.lexists(breadcrumb.breadcrumb_path(routing_root))
        finally:
            lock.release()
    except Exception:
        return False
