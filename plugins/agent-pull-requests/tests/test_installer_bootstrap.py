"""Use the shared standalone installer qualification for the Pull Requests adopter."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

import pytest

_path = (
    Path(__file__).resolve().parents[3]
    / "libs/payload-invocation/tests/test_codespaces_installer_bootstrap.py"
)
_spec = importlib.util.spec_from_file_location("_pull_requests_installer_bootstrap_source", _path)
assert _spec is not None and _spec.loader is not None
_source = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _source
_spec.loader.exec_module(_source)
pytestmark = [
    pytest.mark.portfolio_tier("T2"), pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
]
prepared_uninstall_python = _source.prepared_uninstall_python
seed = _source.seed
test_standalone_installer_seed = _source.test_codespaces_installer_seed
test_native_installer_prepares_before_driver = (
    _source.test_codespaces_native_installer_prepares_before_driver
)
