"""Prepared-only SSH removal with retained runtime and transport custody."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

_path = (
    Path(__file__).resolve().parents[2]
    / "agent-codespaces/tests/native_uninstall/test_external_uninstall_interpreter.py"
)
_spec = importlib.util.spec_from_file_location("_ssh_uninstall_support", _path)
assert _spec is not None and _spec.loader is not None
support = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = support
_spec.loader.exec_module(support)
prepared_uninstall_python = support.prepared_uninstall_python
test_ssh_prepared_uninstall_preserves_state_and_never_uses_ambient_python = (
    support.test_ssh_prepared_uninstall_preserves_state_and_never_uses_ambient_python
)
test_real_native_installer_removes_internal_runtime_using_external_python = (
    support.test_real_native_installer_removes_internal_runtime_using_external_python
)
test_real_selector_enforces_executable_and_prefix_closure = (
    support.test_real_selector_enforces_executable_and_prefix_closure
)
test_external_venv_with_internal_base_prefix_is_refused = (
    support.test_external_venv_with_internal_base_prefix_is_refused
)
