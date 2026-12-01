"""PowerShell fixture compatibility is useful locally, not Windows acceptance."""
from __future__ import annotations

from collections.abc import Callable
import os
import shutil

import pytest

from test_codespaces_installer_bootstrap import (
    Seed, prepared_uninstall_python as prepared_uninstall_python,
    seed as seed,
    test_bridge_stamp_retains_bootstrap_after_checkout_removal as _snapshot_case,
    test_codespaces_installer_seed as _source_case,
)

pytestmark = [
    pytest.mark.portfolio_tier("T2"), pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
    pytest.mark.skipif(os.name == "nt", reason="Native Windows cases have their own packet"),
    pytest.mark.skipif(shutil.which("pwsh") is None, reason="Optional POSIX PowerShell is unavailable"),
]


@pytest.mark.parametrize("shell", ("pwsh",))
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-bridge",), indirect=True)
@pytest.mark.parametrize("mode", ("Inspect", "source-stamp", "snapshot"))
def test_bridge_pwsh_posix_fixture_compatibility(
    seed: Seed, shell: str, materialized: bool, mode: str,
    record_property: Callable[[str, object], None],
) -> None:
    if mode == "snapshot":
        _snapshot_case(seed, shell, materialized, record_property)
    else:
        _source_case(seed, shell, materialized, mode, record_property)
