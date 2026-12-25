"""Admit only the original actor-free cell installer controls."""

from __future__ import annotations

import importlib.util
import concurrent.futures
from pathlib import Path
import sys
from types import ModuleType
from typing import Any, Callable, Literal, TypeVar

import pytest

ROOT = Path(__file__).resolve().parents[2]
T = TypeVar("T")
PROMOTION_UNIT_EXCLUSIONS = {
    "test_release_hash_binds_generated_and_cached_bytes[__pycache__/cached.pyc]":
        "loads bytecode the unit run cannot attribute to a source",
    "test_release_hash_binds_generated_and_cached_bytes[.git/config]":
        "reads actual Git storage",
}


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_identity = _load(
    "promotion_cell_source_identity",
    ROOT / "libs/versioned-runtime/versioned_runtime_source.py",
)
_original = _load(
    "promotion_original_cell_installer",
    ROOT / "tools/promotion_unit_originals/agent_machines_cell_installer.py",
)


@pytest.fixture(autouse=True)
def canonical_source_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "versioned_runtime_source", _identity)
    monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", InlinePool)
    monkeypatch.syspath_prepend(str(ROOT / "libs/versioned-runtime"))
    runtime = importlib.import_module("versioned_runtime")
    for source in (_identity, runtime._runtime_component("versioned_runtime_source")):
        monkeypatch.setattr(
            source._runtime()._runtime_component("versioned_runtime_fingerprint"),
            "ThreadPoolExecutor", InlinePool,
        )


class InlinePool:
    """Keep canonical file framing and reads; substitute only thread execution."""

    def __init__(self, **_options: object) -> None:
        pass

    def __enter__(self) -> "InlinePool":
        return self

    def __exit__(self, *_error: object) -> Literal[False]:
        return False

    def submit(self, function: Callable[..., T], *args: Any, **kwargs: Any) -> concurrent.futures.Future[T]:
        result: concurrent.futures.Future[T] = concurrent.futures.Future()
        try:
            result.set_result(function(*args, **kwargs))
        except BaseException as error:
            result.set_exception(error)
        return result


for _name in (
    "helper", "payload", "owned_runner",
    "test_release_hash_binds_copied_content_and_membership",
    "test_release_hash_rejects_replaced_version_without_source_metadata",
    "test_release_hash_excludes_only_root_publication_owner",
    "test_release_hash_also_binds_source_identity_metadata",
    "test_release_hash_binds_generated_and_cached_bytes",
    "test_release_hash_rejects_linked_payload_inputs",
    "test_release_hash_propagates_incomplete_inventory",
    "test_worker_binds_original_caller_before_payload_identity",
    "test_snapshot_control_launches_disable_bytecode_writes",
    "test_watchdog_uses_whole_tree_owner_and_preserves_output",
    "test_watchdog_refuses_an_inherited_changed_payload",
    "test_watchdog_timeout_is_failure_after_owned_retirement",
    "test_watchdog_refuses_unbounded_deadlines",
):
    globals()[_name] = getattr(_original, _name)
