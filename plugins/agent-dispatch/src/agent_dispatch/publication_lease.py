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
    from .single_instance import SingleInstance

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
        import time
        lock = SingleInstance(routing_root / "cutover.lock")
        deadline = time.monotonic() + max(0.0, lock_timeout)
        acquired = lock.acquire()
        while not acquired and time.monotonic() < deadline:
            time.sleep(0.05)
            acquired = lock.acquire()
        if not acquired:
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
