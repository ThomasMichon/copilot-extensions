from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agent_machines.manifest import RequirementPackage, load_package
from agent_machines.reconcile import manifest_hash, plan, resolve_union
from agent_machines.validator import has_errors, validate

from ._helpers import base_package, write_package


def _pkg(tmp_path: Path, name: str, data: dict[str, Any]) -> RequirementPackage:
    return load_package(write_package(tmp_path / name, "p.yaml", data), source_repo=name)


def _removal_package(name: str, *identities: str) -> dict[str, Any]:
    data = base_package(name, schema_version=3, gate=["*"])
    data["manage"] = {
        "copilot.settings.plugin-activation": {
            "disposition": "ensure-absent",
            "keys": {"enabledPlugins": list(identities)},
        }
    }
    return data


def test_duplicate_plugin_removals_compose(tmp_path: Path) -> None:
    a = _pkg(tmp_path, "a", _removal_package("a/x", "optional@m"))
    b = _pkg(tmp_path, "b", _removal_package("b/x", "optional@m"))
    findings = validate([a, b])
    assert not has_errors(findings)
    removal = plan([a, b], "box-1").removals
    assert removal == [
        {
            "op": "remove",
            "key": "enabledPlugins",
            "item": "optional@m",
            "contributors": ["a/x", "b/x"],
        }
    ]


@pytest.mark.parametrize("managed_value", [True, False])
def test_plugin_removal_conflicts_with_managed_value(
    tmp_path: Path, managed_value: bool
) -> None:
    remove = _pkg(tmp_path, "a", _removal_package("a/x", "optional@m"))
    data = base_package("b/x", gate=["*"])
    data["manage"]["copilot.settings"]["values"]["enabledPlugins"] = {
        "optional@m": managed_value
    }
    managed = _pkg(tmp_path, "b", data)
    findings = validate([remove, managed])
    assert any(f.code == "plugin-activation-conflict" for f in findings)


def test_plugin_removal_conflicts_with_tombstone_group(tmp_path: Path) -> None:
    remove = _pkg(tmp_path, "a", _removal_package("a/x", "optional@m"))
    data = base_package("b/x", gate=["*"])
    data["manage"] = {
        "copilot.settings.plugin-tombstones": {
            "disposition": "enforce",
            "values": {"enabledPlugins": {"optional@m": False}},
        }
    }
    findings = validate([remove, _pkg(tmp_path, "b", data)])
    assert any(f.code == "plugin-activation-conflict" for f in findings)


@pytest.mark.parametrize(
    "identity", ["agent-worktrees@m", "agent-machines@m"]
)
def test_plugin_removal_of_fixed_bootstrap_plugin_is_advisory(
    tmp_path: Path, identity: str
) -> None:
    package = _pkg(tmp_path, "a", _removal_package("a/x", identity))
    findings = validate([package])
    assert not has_errors(findings)
    assert any(
        f.code == "bootstrap-floor" and f.level == "advisory" for f in findings
    )


def test_plugin_removal_protects_declared_bootstrap_floor(tmp_path: Path) -> None:
    data = _removal_package("a/x", "required@m")
    data["bootstrap-floor"] = {"plugins": ["required@m"]}
    package = _pkg(tmp_path, "a", data)
    findings = validate([package])
    assert any(
        f.code == "bootstrap-floor" and f.level == "error" for f in findings
    )


def test_no_conflict_when_scalars_agree(tmp_path: Path) -> None:
    a = _pkg(tmp_path, "a", base_package("a/x", gate=["*"]))
    b = _pkg(tmp_path, "b", base_package("b/x", gate=["*"]))
    findings = validate([a, b])
    assert not has_errors(findings)


def test_scalar_conflict_is_error(tmp_path: Path) -> None:
    a = _pkg(tmp_path, "a", base_package("a/x", gate=["*"]))
    bdata = base_package("b/x", gate=["*"])
    bdata["manage"]["copilot.settings"]["values"]["model"] = "sonnet"
    b = _pkg(tmp_path, "b", bdata)
    findings = validate([a, b])
    assert has_errors(findings)
    assert any(f.code == "enforce-conflict" for f in findings)


def test_list_enforced_is_advisory_not_error(tmp_path: Path) -> None:
    data = base_package("a/x", gate=["*"])
    data["manage"]["copilot.settings"]["values"]["tabs"] = ["sessions", "agents"]
    a = _pkg(tmp_path, "a", data)
    findings = validate([a])
    assert any(f.code == "shape-mismatch" and f.level == "advisory" for f in findings)
    assert not any(f.code == "shape-mismatch" and f.level == "error" for f in findings)


def test_empty_enforced_map_has_no_leaves_or_advisory(tmp_path: Path) -> None:
    data = base_package("a/x", gate=["*"])
    data["manage"]["copilot.settings"]["values"] = {}
    findings = validate([_pkg(tmp_path, "a", data)])
    assert not any(f.code == "shape-mismatch" for f in findings)


def test_nested_enforced_scalars_agree_without_shape_advisory(tmp_path: Path) -> None:
    a_data = base_package("a/x", gate=["*"])
    a_data["manage"] = {
        "copilot.settings.sandbox": {
            "disposition": "enforce",
            "values": {"sandbox": {"enabled": False}},
        }
    }
    b_data = base_package("b/x", gate=["*"])
    b_data["manage"] = {
        "copilot.settings.sandbox": {
            "disposition": "enforce",
            "values": {"sandbox": {"enabled": False}},
        }
    }
    findings = validate([_pkg(tmp_path, "a", a_data), _pkg(tmp_path, "b", b_data)])
    assert not any(f.code == "shape-mismatch" for f in findings)
    assert not has_errors(findings)


def test_nested_enforced_scalar_conflict_is_error(tmp_path: Path) -> None:
    a_data = base_package("a/x", gate=["*"])
    a_data["manage"] = {
        "copilot.settings.sandbox": {
            "disposition": "enforce",
            "values": {"sandbox": {"enabled": False}},
        }
    }
    b_data = base_package("b/x", gate=["*"])
    b_data["manage"] = {
        "copilot.settings.sandbox": {
            "disposition": "enforce",
            "values": {"sandbox": {"enabled": True}},
        }
    }
    findings = validate([_pkg(tmp_path, "a", a_data), _pkg(tmp_path, "b", b_data)])
    conflict = next(f for f in findings if f.code == "enforce-conflict")
    assert "'copilot.settings.sandbox.enabled'" in conflict.message
    assert has_errors(findings)


def test_grouped_and_root_settings_share_conflict_identity(tmp_path: Path) -> None:
    a_data = base_package("a/x", gate=["*"])
    a_data["manage"] = {
        "copilot.settings": {
            "disposition": "enforce",
            "values": {"sandbox": {"enabled": False}},
        }
    }
    b_data = base_package("b/x", gate=["*"])
    b_data["manage"] = {
        "copilot.settings.sandbox": {
            "disposition": "enforce",
            "values": {"sandbox": {"enabled": True}},
        }
    }
    findings = validate([_pkg(tmp_path, "a", a_data), _pkg(tmp_path, "b", b_data)])
    conflict = next(f for f in findings if f.code == "enforce-conflict")
    assert "'copilot.settings.sandbox.enabled'" in conflict.message


def test_scalar_map_shape_conflict_is_error(tmp_path: Path) -> None:
    a_data = base_package("a/x", gate=["*"])
    a_data["manage"] = {
        "copilot.settings": {
            "disposition": "enforce",
            "values": {"sandbox": False},
        }
    }
    b_data = base_package("b/x", gate=["*"])
    b_data["manage"] = {
        "copilot.settings.sandbox": {
            "disposition": "enforce",
            "values": {"sandbox": {"enabled": True}},
        }
    }
    findings = validate([_pkg(tmp_path, "a", a_data), _pkg(tmp_path, "b", b_data)])
    conflict = next(f for f in findings if f.code == "enforce-shape-conflict")
    assert "'copilot.settings.sandbox'" in conflict.message
    assert has_errors(findings)


def test_dotted_json_key_does_not_alias_nested_path(tmp_path: Path) -> None:
    a_data = base_package("a/x", gate=["*"])
    a_data["manage"]["copilot.settings"]["values"] = {"a.b": 1}
    b_data = base_package("b/x", gate=["*"])
    b_data["manage"]["copilot.settings"]["values"] = {"a": {"b": 2}}
    findings = validate([_pkg(tmp_path, "a", a_data), _pkg(tmp_path, "b", b_data)])
    assert not any(f.code == "enforce-conflict" for f in findings)


def test_known_collection_map_stays_opaque_and_advisory(tmp_path: Path) -> None:
    data = base_package("a/x", gate=["*"])
    data["manage"]["copilot.settings"]["values"]["enabledPlugins"] = {
        "optional@example": True
    }
    findings = validate([_pkg(tmp_path, "a", data)])
    advisory = next(f for f in findings if f.code == "shape-mismatch")
    assert "'copilot.settings.enabledPlugins'" in advisory.message
    assert not any(f.code == "enforce-conflict" for f in findings)


def test_bool_and_numeric_scalar_values_conflict(tmp_path: Path) -> None:
    a_data = base_package("a/x", gate=["*"])
    a_data["manage"]["copilot.settings"]["values"]["enabled"] = True
    b_data = base_package("b/x", gate=["*"])
    b_data["manage"]["copilot.settings"]["values"]["enabled"] = 1
    findings = validate([_pkg(tmp_path, "a", a_data), _pkg(tmp_path, "b", b_data)])
    assert any(f.code == "enforce-conflict" for f in findings)


def test_malformed_bootstrap_collections_report_shape_without_crashing(tmp_path: Path) -> None:
    data = base_package("a/x", gate=["*"])
    data["manage"]["copilot.settings"]["values"].update(
        {
            "enabledPlugins": ["agent-worktrees@copilot-extensions"],
            "extraKnownMarketplaces": ["copilot-extensions"],
        }
    )
    findings = validate([_pkg(tmp_path, "a", data)])
    shape_paths = {f.message.split("'", 2)[1] for f in findings if f.code == "shape-mismatch"}
    assert shape_paths == {
        "copilot.settings.enabledPlugins",
        "copilot.settings.extraKnownMarketplaces",
    }


def test_omitted_enforce_values_do_not_create_shape_conflict(tmp_path: Path) -> None:
    a_data = base_package("a/x", gate=["*"])
    a_data["manage"] = {"copilot.settings.empty": {"disposition": "enforce"}}
    b_data = base_package("b/x", gate=["*"])
    findings = validate([_pkg(tmp_path, "a", a_data), _pkg(tmp_path, "b", b_data)])
    assert not any(f.code == "enforce-shape-conflict" for f in findings)


def test_unhandled_enforce_surface_is_not_settings_conflict_domain(tmp_path: Path) -> None:
    a_data = base_package("a/x", gate=["*"])
    a_data["manage"] = {
        "custom.unhandled": {
            "disposition": "enforce",
            "values": {"nested": {"value": 1}},
        }
    }
    b_data = base_package("b/x", gate=["*"])
    b_data["manage"] = {
        "custom.unhandled": {
            "disposition": "enforce",
            "values": {"nested": {"value": 2}},
        }
    }
    findings = validate([_pkg(tmp_path, "a", a_data), _pkg(tmp_path, "b", b_data)])
    assert not any(f.code.startswith("enforce-") for f in findings)


def test_bootstrap_floor_global_disable_is_advisory(tmp_path: Path) -> None:
    data = base_package("a/x", gate=["*"])
    data["manage"]["copilot.settings"]["values"]["enabledPlugins"] = {
        "agent-worktrees@copilot-extensions": False
    }
    a = _pkg(tmp_path, "a", data)
    findings = validate([a])
    assert not has_errors(findings)
    assert any(
        f.code == "bootstrap-floor" and f.level == "advisory" for f in findings
    )


def test_bootstrap_floor_declared_plugin_disable_remains_error(tmp_path: Path) -> None:
    data = base_package("a/x", gate=["*"])
    data["bootstrap-floor"] = {"plugins": ["agent-worktrees@copilot-extensions"]}
    data["manage"]["copilot.settings"]["values"]["enabledPlugins"] = {
        "agent-worktrees@copilot-extensions": False
    }
    findings = validate([_pkg(tmp_path, "a", data)])
    assert has_errors(findings)
    assert any(
        f.code == "bootstrap-floor" and f.level == "error" for f in findings
    )
    assert not any(
        f.code == "bootstrap-floor" and f.level == "advisory" for f in findings
    )


def test_bootstrap_floor_global_disable_in_grouped_settings_is_advisory(
    tmp_path: Path,
) -> None:
    data = base_package("a/x", gate=["*"])
    data["manage"] = {
        "copilot.settings.plugins": {
            "disposition": "enforce",
            "values": {
                "enabledPlugins": {"agent-worktrees@copilot-extensions": False}
            },
        }
    }
    findings = validate([_pkg(tmp_path, "a", data)])
    assert not has_errors(findings)
    assert any(
        f.code == "bootstrap-floor" and f.level == "advisory" for f in findings
    )


def test_enabled_plugin_tombstone_requires_schema2(tmp_path: Path) -> None:
    data = base_package(schema_version=1)
    data["manage"]["copilot.settings.plugins"] = {
        "disposition": "ensure-present",
        "values": {"enabledPlugins": {"legacy@example": False}},
    }
    package = _pkg(tmp_path, "legacy", data)

    findings = validate([package])

    assert any(
        finding.code == "schema-capability"
        and finding.level == "error"
        and "schema_version 2 is required" in finding.message
        for finding in findings
    )


def test_schema1_enforced_plugin_disable_is_not_a_tombstone(tmp_path: Path) -> None:
    data = base_package(schema_version=1)
    data["manage"]["copilot.settings"] = {
        "disposition": "enforce",
        "values": {"enabledPlugins": {"legacy@example": False}},
    }
    package = _pkg(tmp_path, "legacy", data)

    findings = validate([package])

    assert not any(finding.code == "schema-capability" for finding in findings)


def test_plugin_tombstone_group_is_valid_under_schema1(tmp_path: Path) -> None:
    data = base_package(schema_version=1)
    data["manage"]["copilot.settings.plugin-tombstones"] = {
        "disposition": "enforce",
        "values": {"enabledPlugins": {"legacy@example": False}},
    }
    package = _pkg(tmp_path, "legacy", data)

    findings = validate([package])

    assert not any(
        finding.code in {"plugin-tombstone-contract", "shape-mismatch"}
        for finding in findings
    )


@pytest.mark.parametrize(
    "spec",
    [
        {
            "disposition": "ensure-present",
            "values": {"enabledPlugins": {"legacy@example": False}},
        },
        {
            "disposition": "enforce",
            "values": {"enabledPlugins": {"legacy@example": True}},
        },
        {
            "disposition": "enforce",
            "values": {"enabledPlugins": {"legacy@example": False}, "model": "x"},
        },
    ],
)
def test_plugin_tombstone_group_rejects_invalid_shapes(
    tmp_path: Path, spec: dict[str, Any]
) -> None:
    data = base_package(schema_version=1)
    data["manage"]["copilot.settings.plugin-tombstones"] = spec
    package = _pkg(tmp_path, "legacy", data)

    findings = validate([package])

    assert any(
        finding.code == "plugin-tombstone-contract"
        and finding.level == "error"
        for finding in findings
    )


def test_bootstrap_floor_marketplace_union(tmp_path: Path) -> None:
    data = base_package("a/x", gate=["*"])
    data["manage"]["copilot.settings"]["values"]["extraKnownMarketplaces"] = {
        "some-other-market": {}
    }
    a = _pkg(tmp_path, "a", data)
    findings = validate([a])
    assert any(f.code == "bootstrap-floor" for f in findings)


def test_ignored_grouped_settings_do_not_affect_bootstrap_floor(tmp_path: Path) -> None:
    data = base_package("a/x", gate=["*"])
    data["manage"] = {
        "copilot.settings.plugins": {
            "disposition": "ignore",
            "values": {"extraKnownMarketplaces": {"some-other-market": {}}},
        }
    }
    findings = validate([_pkg(tmp_path, "a", data)])
    assert not any(f.code == "bootstrap-floor" for f in findings)


def test_plan_and_drift_key_stable(tmp_path: Path) -> None:
    a = _pkg(tmp_path, "a", base_package("a/x", gate=["*"]))
    p1 = plan([a], "box-1")
    p2 = plan([a], "box-1")
    assert p1.drift_key == p2.drift_key
    assert "copilot.settings" in {s.key for s in p1.surfaces}
    assert p1.package_sources == [{"package": "a/x", "source_repo": "a"}]


def test_drift_key_changes_with_content(tmp_path: Path) -> None:
    a = _pkg(tmp_path, "a", base_package("a/x", gate=["*"]))
    bdata = base_package("a/x", gate=["*"])
    bdata["manage"]["copilot.settings"]["values"]["model"] = "different"
    b = _pkg(tmp_path, "b", bdata)
    assert manifest_hash(resolve_union([a], "box-1")) != manifest_hash(resolve_union([b], "box-1"))


def test_drift_key_includes_source_modules_and_resources(tmp_path: Path) -> None:
    base = base_package("shared/package", gate=["*"])
    a = _pkg(tmp_path, "a", base)

    source_changed = _pkg(tmp_path, "b", base)
    assert manifest_hash([a]) != manifest_hash([source_changed])

    module_data = base_package("shared/package", gate=["*"])
    module_data["modules"] = [
        {
            "name": "probe",
            "windows": {"command": ["pwsh", "-File", "tools/probe.ps1"]},
        }
    ]
    module_changed = load_package(
        write_package(tmp_path / "a-module", "p.yaml", module_data),
        source_repo="a",
    )
    assert manifest_hash([a]) != manifest_hash([module_changed])

    resource_data = base_package("shared/package", gate=["*"])
    resource_data["resources"] = [
        {
            "type": "package",
            "manager": "winget",
            "id": "Example.Tool",
        }
    ]
    resource_changed = load_package(
        write_package(tmp_path / "a-resource", "p.yaml", resource_data),
        source_repo="a",
    )
    assert manifest_hash([a]) != manifest_hash([resource_changed])
