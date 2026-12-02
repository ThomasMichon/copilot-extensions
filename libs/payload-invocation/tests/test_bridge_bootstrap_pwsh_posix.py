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
from test_bridge_installer_construction import test_bridge_application_construction as _construction_case
from test_bridge_installer_feed import test_bridge_feed_precedes_service_transition as _preflight_case
from test_logger_installer_feed import test_logger_feed_discovery as _feed_case
from test_bridge_prepared_uninstall import native_removal_driver_case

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


@pytest.mark.parametrize("shell", ("pwsh",))
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-bridge",), indirect=True)
@pytest.mark.parametrize("mode", (
    "construction-install", "construction-update", "construction-legacy", "construction-unprepared",
    "feed-pip-env", "feed-relative-config", "feed-relative-site", "feed-invalid-config",
    "feed-missing-support", "feed-reuse-invalid-config",
    "preflight-construct", "preflight-reuse",
    "migration-construct", "migration-reuse",
))
def test_bridge_pwsh_posix_construction_compatibility(
    seed: Seed, shell: str, materialized: bool, mode: str,
    record_property: Callable[[str, object], None],
) -> None:
    kind, scenario = mode.split("-", 1)
    if kind in ("preflight", "migration"):
        _preflight_case(
            seed, shell, materialized, scenario == "reuse",
            "install" if kind == "migration" else "update", record_property,
        )
    elif kind == "feed":
        _feed_case(seed, shell, materialized, scenario, record_property)
    else:
        _construction_case(
            seed, shell, materialized, "install" if scenario == "unprepared" else scenario,
            "unprepared" if scenario == "unprepared" else "build", record_property,
        )


@pytest.mark.parametrize("shell", ("pwsh",))
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-bridge",), indirect=True)
@pytest.mark.parametrize("scenario", ("missing-uv", "cached-uv", "stalled-driver-selection"))
def test_bridge_pwsh_posix_driver_capture_compatibility(
    seed: Seed, shell: str, materialized: bool, scenario: str,
) -> None:
    native_removal_driver_case(seed, shell, materialized, scenario, actual_entry=False)
