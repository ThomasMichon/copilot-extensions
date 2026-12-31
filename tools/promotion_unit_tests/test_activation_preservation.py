"""Run original preservation assertions with synthetic, non-native file reads."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_source(name: str, path: Path) -> ModuleType:
    specification = importlib.util.spec_from_file_location(name, path)
    assert specification and specification.loader
    module = importlib.util.module_from_spec(specification)
    sys.modules[name] = module
    specification.loader.exec_module(module)
    return module


for _library, _package in (
    ("dropin-registry", "dropin_registry"),
    ("plugin-resolve", "plugin_resolve"),
    ("single-instance-lease", "single_instance_lease"),
    ("plugin-activation", "plugin_activation"),
):
    _load_source(_package, ROOT / "libs" / _library / "src" / _package / "__init__.py")
_original = _load_source(
    "promotion_original_activation_preservation",
    ROOT / "libs/plugin-activation/tests/test_preservation.py",
)


@pytest.fixture(autouse=True)
def _synthetic_file_operations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_original.state, "open_binary_shared", lambda path: path.open("rb"))
    monkeypatch.setattr(_original.state, "_replace_state", os.replace)


for _name, _function in vars(_original).items():
    if _name.startswith("test_"):
        assert _name not in globals(), f"duplicate original preservation test: {_name}"
        globals()[_name] = _function


_identity_original = _load_source(
    "promotion_original_activation_identity",
    ROOT / "libs/plugin-activation/tests/test_plugin_activation.py",
)
for _name in (
    "test_project_identity_memo_unit_work_counts",
    "test_project_identity_memo_unit_failed_probe",
    "test_project_identity_memo_unit_worktree_directives",
    "test_project_identity_memo_unit_a_b_a_write_metadata",
    "test_project_identity_memo_unit_rejects_legacy_origin",
    "test_project_identity_memo_unit_native_write_version",
    "test_project_identity_memo_unit_windows_handle_cleanup",
    "test_explicit_copilot_home_selects_its_settings_and_installed_payload",
    "test_explicit_copilot_home_resolves_relative_marketplace_without_moving_user_registry",
):
    assert _name not in globals(), f"duplicate original identity test: {_name}"
    globals()[_name] = getattr(_identity_original, _name)
