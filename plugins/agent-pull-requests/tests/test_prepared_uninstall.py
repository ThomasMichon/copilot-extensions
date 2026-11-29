"""Prepared-only Pull Requests removal, independent of application imports."""
from __future__ import annotations

from collections.abc import Callable
import importlib.util
from pathlib import Path
import sys

import pytest

_path = (
    Path(__file__).resolve().parents[2]
    / "agent-codespaces/tests/native_uninstall/test_external_uninstall_interpreter.py"
)
_spec = importlib.util.spec_from_file_location("_pull_requests_uninstall_support", _path)
assert _spec is not None and _spec.loader is not None
support = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = support
_spec.loader.exec_module(support)
prepared_uninstall_python = support.prepared_uninstall_python


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize(
    "mode",
    ("remove", "remove-versioned", "missing-uv", "missing-python", "missing-provider",
     "internal-bootstrap", "foreign"),
)
def test_prepared_uninstall_preserves_state_without_ambient_python(
    tmp_path: Path,
    shell: str,
    materialized: bool,
    mode: str,
    prepared_uninstall_python: tuple[Path, Path, Path],
    record_property: Callable[[str, object], None],
) -> None:
    support.prepared_uninstall_case(
        tmp_path, shell, materialized, mode, prepared_uninstall_python, record_property,
        plugin="agent-pull-requests",
    )
