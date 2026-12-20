"""Reuse explicitly admitted in-process projection cases; CLI cases stay development-only."""

from pathlib import Path

import pytest

from bundle_input_cases import TestBundleInputs as _InputCases

PROMOTION_UNIT_EXCLUSIONS = {
    "TestBundleInputs::test_cli_generate_check_and_drift_are_real_consumer_contracts":
        "runs the real CLI in a subprocess",
    "TestBundleInputs::test_default_and_cli_still_refuse_linux_local_wheel":
        "runs the real CLI in a subprocess",
}


def test_resolver_settings_admit_cache_keys_but_not_resolver_keys(tmp_path: Path) -> None:
    """cache-keys only key uv's build cache, so they never block a lock input."""
    import bundle_lock

    manifest = tmp_path / "pyproject.toml"
    admitted = {"project": {"name": "fixture"}, "tool": {"uv": {"cache-keys": [{"file": "pyproject.toml"}]}}}
    bundle_lock._resolver_settings(tmp_path, manifest, admitted, {})
    refused = {"project": {"name": "fixture"}, "tool": {"uv": {"extra-index-url": "https://example.invalid/simple"}}}
    with pytest.raises(bundle_lock.InputError, match="resolver settings cannot be preserved"):
        bundle_lock._resolver_settings(tmp_path, manifest, refused, {})


class TestBundleInputs(_InputCases):
    @pytest.fixture(autouse=True)
    def synthetic_marker_defaults(
        self, monkeypatch: pytest.MonkeyPatch, windows_target: dict[str, str],
    ) -> None:
        monkeypatch.setattr("packaging.markers.default_environment", lambda: dict(windows_target))
