"""Tests for uv 0.13.13+ index_options: IndexLocations settings projections."""

from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent
POLICY_PATH = ROOT / "libs" / "installer-engine" / "installer_dependency_policy.py"
NOW = datetime(2026, 10, 13, 0, 0, 0, tzinfo=timezone.utc)


def _load_policy() -> ModuleType:
    spec = importlib.util.spec_from_file_location("test_uv_01313_dependency_policy", POLICY_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


POLICY = _load_policy()


def _projection(operation: str, *, index_field: str = "index_options", flat: str = "", index_cutoff: str = "None") -> str:
    block = "PipInstallSettings" if operation == "install" else "PipCompileSettings"
    return (
        "GlobalSettings { quiet: 0, }\n"
        f"{block} {{\n"
        "    settings: PipSettings {\n"
        "        dependency_mode: Transitive,\n"
        "        build_isolation: Isolate,\n"
        f"        {index_field}: IndexLocations {{\n"
        "            indexes: [\n"
        "                Index {\n"
        f"                    exclude_newer: {index_cutoff},\n"
        "                },\n"
        "            ],\n"
        f"            flat_index: [{flat}],\n"
        "        },\n"
        "        exclude_newer: ExcludeNewer { global: None, package: ExcludeNewerPackage({}), },\n"
        "    },\n"
        "}\n"
    )


@pytest.mark.parametrize("operation", ["install", "compile"])
def test_uv_01313_index_options_projection_is_accepted_and_validated(operation: str) -> None:
    expected = ["--exclude-newer", "2026-10-06T00:00:00Z"] + (["--reinstall"] if operation == "install" else [])
    assert POLICY.cutoff_arguments(_projection(operation), now=NOW, _operation=operation) == expected
    assert POLICY.cutoff_arguments(
        _projection(operation, index_field="index_locations"), now=NOW, _operation=operation,
    ) == expected

    with pytest.raises(POLICY.DependencyPolicyError, match="flat-index"):
        POLICY.cutoff_arguments(
            _projection(operation, flat='"https://example.invalid/wheels"'),
            now=NOW, _operation=operation,
        )
    with pytest.raises(POLICY.DependencyPolicyError, match="index-specific"):
        POLICY.cutoff_arguments(
            _projection(operation, index_cutoff="Some(Disabled)"),
            now=NOW, _operation=operation,
        )
    duplicate = _projection(operation).replace(
        "index_options: IndexLocations {",
        "index_locations: IndexLocations { indexes: [], flat_index: [], },\n        index_options: IndexLocations {",
    )
    with pytest.raises(POLICY.DependencyPolicyError, match="registry source"):
        POLICY.cutoff_arguments(duplicate, now=NOW, _operation=operation)
