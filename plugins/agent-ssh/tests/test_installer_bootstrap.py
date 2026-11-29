"""Qualify SSH's real early helpers through the shared offline bootstrap packet."""
from __future__ import annotations

from collections.abc import Callable
import importlib.util
from pathlib import Path
import sys

import pytest

_path = (
    Path(__file__).resolve().parents[3]
    / "libs/payload-invocation/tests/test_codespaces_installer_bootstrap.py"
)
_spec = importlib.util.spec_from_file_location("_ssh_installer_seed", _path)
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
test_ssh_source_status_reuses_bootstrap = _source.test_ssh_source_status_reuses_bootstrap
test_ssh_stamp_retains_bootstrap_after_checkout_removal = (
    _source.test_ssh_stamp_retains_bootstrap_after_checkout_removal
)


@pytest.mark.parametrize("shell", _source.support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-ssh",), indirect=True)
@pytest.mark.parametrize(
    "mode", ("Prepare", "Inspect", "missing-uv", "missing-request", "unprepared",
             "cold-uv", "source-install", "source-stamp", "status"),
)
def test_ssh_installer_seed(
    seed: object, shell: str, materialized: bool, mode: str,
    record_property: Callable[[str, object], None],
) -> None:
    _source.test_codespaces_installer_seed(seed, shell, materialized, mode, record_property)
