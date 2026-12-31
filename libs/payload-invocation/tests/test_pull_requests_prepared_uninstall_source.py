"""Expose prepared-only Pull Requests removal without loading its service."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

import pytest

_path = (
    Path(__file__).resolve().parents[3]
    / "plugins/agent-pull-requests/tests/test_prepared_uninstall.py"
)
_spec = importlib.util.spec_from_file_location("_pull_requests_prepared_uninstall_source", _path)
assert _spec is not None and _spec.loader is not None
_source = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _source
_spec.loader.exec_module(_source)
pytestmark = [
    pytest.mark.portfolio_tier("T2"), pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
]
prepared_uninstall_python = _source.prepared_uninstall_python
test_prepared_uninstall_preserves_state_without_ambient_python = (
    _source.test_prepared_uninstall_preserves_state_without_ambient_python
)
test_real_native_installer_removes_internal_runtime_using_external_python = (
    _source.support.test_real_native_installer_removes_internal_runtime_using_external_python
)
test_real_selector_enforces_executable_and_prefix_closure = (
    _source.support.test_real_selector_enforces_executable_and_prefix_closure
)
test_external_venv_with_internal_base_prefix_is_refused = (
    _source.support.test_external_venv_with_internal_base_prefix_is_refused
)
