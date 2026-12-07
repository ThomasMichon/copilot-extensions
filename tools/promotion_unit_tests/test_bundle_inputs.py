"""Reuse explicitly admitted in-process projection cases; CLI cases stay development-only."""

import pytest

from bundle_input_cases import TestBundleInputs as _InputCases

PROMOTION_UNIT_EXCLUSIONS = {
    "TestBundleInputs::test_cli_generate_check_and_drift_are_real_consumer_contracts":
        "runs the real CLI in a subprocess",
    "TestBundleInputs::test_default_and_cli_still_refuse_linux_local_wheel":
        "runs the real CLI in a subprocess",
}


class TestBundleInputs(_InputCases):
    @pytest.fixture(autouse=True)
    def synthetic_marker_defaults(
        self, monkeypatch: pytest.MonkeyPatch, windows_target: dict[str, str],
    ) -> None:
        monkeypatch.setattr("packaging.markers.default_environment", lambda: dict(windows_target))
