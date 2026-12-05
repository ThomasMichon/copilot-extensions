"""Actor-free route selection and native activity reconciliation."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
BRIDGE = "plugins/agent-bridge/src/agent_bridge/"


def load(monkeypatch: pytest.MonkeyPatch, name: str, relative: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def fleet_module(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    root = "_active_fleet"
    package = ModuleType(root)
    package.__path__ = []
    monkeypatch.setitem(sys.modules, root, package)
    for name in ("bridge_native_activity", "bridge_observations", "bridge_inventory", "bridge_merge"):
        load(monkeypatch, root + "." + name, BRIDGE + name + ".py")
    errors = ModuleType(root + ".remote_errors")
    setattr(errors, "RemoteBridgeError", RuntimeError)
    monkeypatch.setitem(sys.modules, errors.__name__, errors)
    return load(monkeypatch, root + ".bridge_fleet_inventory", BRIDGE + "bridge_fleet_inventory.py")


def test_declared_fleet_keeps_excluded_and_unroutable_sources_without_guessing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = load(monkeypatch, "_declared_fleet", BRIDGE + "bridge_declared_fleet.py")
    machines = {
        "available": SimpleNamespace(
            ssh_ready=True, ssh_environments=[SimpleNamespace(alias="declared-profile")],
        ),
        "excluded": SimpleNamespace(
            ssh_ready=True, ssh_environments=[SimpleNamespace(alias="excluded-profile")],
        ),
        "venue": SimpleNamespace(ssh_ready=False, ssh_environments=[]),
    }
    state = SimpleNamespace(resolver=SimpleNamespace(
        machines=machines, _local_machine=None, namespace_resolvers={},
    ))
    routes, unavailable, providers = helper.declared_sources(state, ["excluded"])
    assert routes == ["available"]
    assert unavailable["excluded"]["reason"] == "excluded"
    assert unavailable["venue"]["reason"] == "declared_route_unavailable"
    assert providers["complete"] is True
    with pytest.raises(ValueError, match="exclusion"):
        helper.declared_sources(state, ["not-declared"])


def test_declared_fleet_keeps_profile_failures_and_valid_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = load(monkeypatch, "_declared_fleet", BRIDGE + "bridge_declared_fleet.py")
    state = SimpleNamespace(resolver=SimpleNamespace(
        machines={"available": SimpleNamespace(
            ssh_ready=True, ssh_environments=[SimpleNamespace(alias="declared-profile")],
        )},
        _local_machine=None, namespace_resolvers={},
        topology_errors=["a declared profile could not load"],
    ))
    routes, unavailable, _providers = helper.declared_sources(state, [])
    assert routes == ["available"]
    assert unavailable["topology"]["availability"] == "unavailable"
    assert unavailable["topology"]["complete"] is False
    assert unavailable["topology"]["error_count"] == 1


def test_declared_single_environment_alias_excludes_its_machine_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = load(monkeypatch, "_declared_fleet", BRIDGE + "bridge_declared_fleet.py")
    state = SimpleNamespace(resolver=SimpleNamespace(
        machines={"machine": SimpleNamespace(
            ssh_ready=True, ssh_environments=[SimpleNamespace(alias="declared-profile")],
        )},
        _local_machine=None, namespace_resolvers={},
    ))
    routes, unavailable, _providers = helper.declared_sources(state, ["DECLARED-PROFILE"])
    assert routes == []
    assert unavailable["machine"]["reason"] == "excluded"


def test_excluded_provider_venue_suppresses_all_of_its_declared_machine_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet_module(monkeypatch)
    provider = ModuleType("_active_fleet.potential_target_inventory")
    setattr(provider, "_namespaces", lambda *_args: (
        [{"handle": "container:venue", "machine": "venue-machine", "namespace": "container"}],
        {"complete": True},
    ))
    monkeypatch.setitem(sys.modules, provider.__name__, provider)
    helper = load(
        monkeypatch, "_active_fleet.bridge_declared_fleet", BRIDGE + "bridge_declared_fleet.py",
    )
    state = SimpleNamespace(resolver=SimpleNamespace(
        machines={
            "venue-machine": SimpleNamespace(
                ssh_ready=True,
                ssh_environments=[
                    SimpleNamespace(alias="venue-linux"), SimpleNamespace(alias="venue-windows"),
                ],
            ),
            "other": SimpleNamespace(
                ssh_ready=True, ssh_environments=[SimpleNamespace(alias="other-profile")],
            ),
        },
        _local_machine=None, namespace_resolvers={"container": object()},
    ))
    routes, unavailable, _providers = helper.declared_sources(state, ["CONTAINER:VENUE"])
    assert routes == ["other"]
    for name in ("venue-linux", "venue-windows", "container:venue"):
        assert unavailable[name]["reason"] == "excluded"


@pytest.mark.parametrize("platform", ["windows", "wsl"])
def test_local_environment_alias_is_independent_of_sibling_readiness(
    monkeypatch: pytest.MonkeyPatch, platform: str,
) -> None:
    helper = load(monkeypatch, "_declared_fleet", BRIDGE + "bridge_declared_fleet.py")
    environments = [
        SimpleNamespace(name="windows", alias="machine"),
        SimpleNamespace(name="wsl", alias="machine-wsl"),
    ]
    machine = SimpleNamespace(key="machine", ssh_ready=False, ssh_environments=environments)
    state = SimpleNamespace(resolver=SimpleNamespace(
        machines={"machine": machine}, _local_machine=machine, _local_platform=platform,
        namespace_resolvers={},
        resolve_ssh_environment=lambda _host: (machine, environments[1]),
    ))
    routes, unavailable, _providers = helper.declared_sources(state, [])
    local_alias = "machine" if platform == "windows" else "machine-wsl"
    sibling = "machine-wsl" if platform == "windows" else "machine"
    assert routes == [local_alias]
    assert unavailable[sibling]["reason"] == "declared_route_not_ready"


def observed(native: str, *, active: bool | None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "handle": "workspace", "worktree_id": "workspace",
        "machine": "execution", "project": "example", "namespace": "local",
        "directory": "/work/example", "session_id": native,
        "status": "running", "live": True, "control": "registered", "sources": ["fixture"],
    }
    if active is not None:
        row["active"] = active
    return {
        "availability": "available", "complete": True, "identity_complete": True,
        "activity_complete": active is not None, "bridges": [row],
    }


def test_current_native_activity_overrides_a_legacy_phantom_without_hiding_old_support(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = fleet_module(monkeypatch)
    report = helper._report({
        "old-observer": observed("previous-native", active=None),
        "current-observer": observed("current-native", active=True),
    }, active=True)
    (row,) = report["bridges"]
    assert row["session_id"] == "current-native"
    assert row["active"] is True
    assert report["complete"] is False
    assert report["sources"]["hosts"]["old-observer"]["activity_complete"] is False


def test_observed_native_joins_a_registration_without_requiring_scope_enrollment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet_module(monkeypatch)
    helper = sys.modules["_active_fleet.bridge_inventory"]
    report = helper.project_bridges([{
        "kind": "worktree", "handle": "workspace", "project": "example",
        "worktree": {
            "id": "workspace", "machine": "execution", "path": "/work/example",
            "session_count": 1, "last_session_id": "previous-native",
            "session_lock_live": True, "live_session_ids": ["current-native"],
        },
    }, {
        "kind": "live", "handle": "current-native",
        "registration": {"session_id": "current-native", "cwd": "/work/example", "status": "live"},
    }], {"worktrees": {"completeness": "complete", "freshness": "fresh"}})
    (row,) = report["bridges"]
    assert row["session_id"] == row["registered_session_id"] == "current-native"
    assert row["project"] == "example"
    assert row["active"] is True
    assert report["activity_complete"] is True


def test_conflicting_native_activity_does_not_pass_the_active_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = fleet_module(monkeypatch)
    report = helper._report({
        "observer-a": observed("native", active=True),
        "observer-b": observed("native", active=False),
    }, active=True)
    assert report["bridges"] == []
    assert report["activity_complete"] is False
    assert report["complete"] is False


def test_active_evidence_does_not_hide_an_ambiguous_native_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = fleet_module(monkeypatch)
    ambiguous = observed("native-a", active=None)
    ambiguous["bridges"][0].update(
        session_id=None, control="unavailable", control_reason="identity_ambiguous",
        observed_session_ids=["native-a", "native-b"],
    )
    observations = {
        "current-observer": observed("native-a", active=True),
        "ambiguous-observer": ambiguous,
    }
    report = helper._report(observations)
    (row,) = report["bridges"]
    assert row["session_id"] is None
    assert row["control"] == "unavailable"
    assert row["control_reason"] == "identity_ambiguous"
    assert row["observed_session_ids"] == ["native-a", "native-b"]
    assert row["active"] is None
    assert report["complete"] is False
    assert helper._report(observations, active=True)["bridges"] == []


def test_selected_native_keeps_registered_control_from_other_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = fleet_module(monkeypatch)
    current = observed("native", active=True)
    current["bridges"][0].update(
        control="unavailable", route={"kind": "worktree", "handle": "workspace"},
    )
    inbox = observed("native", active=None)
    inbox["bridges"][0].update(
        registered_session_id="native",
        route={"kind": "live", "handle": "workspace", "session_id": "native"},
    )
    result = helper._report({"current-observer": current, "inbox-observer": inbox}, active=True)
    (row,) = result["bridges"]
    assert row["active"] is True
    assert row["control"] == "registered"
    assert row["session_id"] == row["registered_session_id"] == "native"
    assert row["route"]["host"] == "inbox-observer"
