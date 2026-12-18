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
