"""Potential placements retain uncertainty without consulting an execution owner."""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
BRIDGE = ROOT / "plugins/agent-bridge/src/agent_bridge"


def load(monkeypatch: pytest.MonkeyPatch, filename: str) -> Any:
    name = "_potential_" + filename
    spec = importlib.util.spec_from_file_location(name, BRIDGE / (filename + ".py"))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("last_native", [None, "original"])
@pytest.mark.parametrize("status", ["stopped", "failed", "idle"])
def test_missing_history_never_frees_a_cached_placement(
    monkeypatch: pytest.MonkeyPatch, last_native: str | None, status: str,
) -> None:
    helper = load(monkeypatch, "potential_targets")
    workspace = {
        "kind": "worktree", "handle": "workspace", "project": "sample",
        "machine": "fixture", "owner": "profile", "namespace": None,
        "last_session_id": last_native, "session_count": 0,
        "directory": "/work/retained", "transport": {"type": "local", "host": None},
    }
    session = {
        "session_id": "managed", "native_session_id": "original", "status": status,
        "worktree_id": "workspace", "agent_name": "profile", "machine": "fixture",
        "project": "sample", "directory": "/work/retained",
        "transport": {"type": "local", "host": None},
    }
    for sessions in ([], [session]):
        report = helper.project(
            [workspace], sessions, {"worktrees": {"complete": False}},
            project="sample",
        )
        row = report["targets"][0]
        assert row["assignment"]["status"] == (
            "assigned" if sessions or last_native else "unknown"
        )
        assert row["allocation"]["admission"] == "required"
        assert row["allocation"]["behavior"] == (
            "explicit-resume" if sessions or last_native else "owner-defined"
        )
        assert report["complete"] is False
        assert workspace["session_count"] == 0


def test_assignment_conflict_and_host_scope_remain_separate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = load(monkeypatch, "potential_targets")
    targets = [{
        "kind": "worktree", "handle": "workspace", "project": "sample",
        "owner": "profile", "machine": "fixture", "namespace": None,
        "last_session_id": "original",
        "directory": "/work/retained", "transport": {"type": "local", "host": None},
    }]
    sessions = [
        {"session_id": "other-host", "native_session_id": "foreign", "status": "idle",
         "machine": "elsewhere", "worktree_id": "workspace", "agent_name": "profile",
         "project": "sample", "directory": "/work/retained",
         "transport": {"type": "local", "host": None}},
        {"session_id": "local", "native_session_id": "conflict", "status": "stopped",
         "machine": "fixture", "worktree_id": "workspace", "agent_name": "profile",
         "project": "sample", "directory": "/work/retained",
         "transport": {"type": "local", "host": None}},
    ]
    report = helper.project(targets, sessions, {}, project="sample")
    assert report["targets"][0]["assignment"] == {
        "status": "conflict", "native_session_ids": ["conflict", "original"],
        "managed_session_ids": ["local"],
    }
    assert report["targets"][0]["allocation"]["behavior"] == "inspect-conflict"


@pytest.mark.parametrize("mismatch", ["owner", "project", "directory", "transport-type", "transport-host"])
def test_assignment_requires_retained_owner_scope_and_transport(
    monkeypatch: pytest.MonkeyPatch, mismatch: str,
) -> None:
    helper = load(monkeypatch, "potential_targets")
    workspace = {
        "kind": "worktree", "handle": "workspace", "owner": "profile", "project": "sample",
        "machine": "fixture", "directory": "/work/retained", "last_session_id": "original",
        "transport": {"type": "ssh", "host": "alias-a"},
    }
    session = {
        "session_id": "foreign", "native_session_id": "different", "status": "stopped",
        "agent_name": "profile", "project": "sample", "directory": "/work/retained",
        "machine": "fixture", "worktree_id": "workspace",
        "transport": {"type": "ssh", "host": "alias-a"},
    }
    if mismatch == "owner":
        session["agent_name"] = "other-profile"
    elif mismatch.startswith("transport-"):
        session["transport"] = {
            "type": "local" if mismatch == "transport-type" else "ssh",
            "host": None if mismatch == "transport-type" else "alias-b",
        }
    else:
        session[mismatch] = "different"
    row = helper.project([workspace], [session], {}, project="sample")["targets"][0]
    assert row["assignment"] == {
        "status": "assigned", "native_session_ids": ["original"], "managed_session_ids": [],
    }
    assert row["allocation"]["behavior"] == "explicit-resume"


@pytest.mark.parametrize("kind", ["worktree", "agent"])
@pytest.mark.parametrize("machine", [None, "fixture", "foreign"])
def test_retained_machine_identity_qualifies_both_workspace_and_profile_assignment(
    monkeypatch: pytest.MonkeyPatch, kind: str, machine: str | None,
) -> None:
    helper = load(monkeypatch, "potential_targets")
    target = {
        "kind": kind, "handle": "profile", "owner": "profile", "project": "sample",
        "machine": "fixture", "directory": "/work/retained",
        "transport": {"type": "ssh", "host": "reused-alias"},
    }
    session = {
        "session_id": "managed", "native_session_id": "original", "status": "stopped",
        "agent_name": "profile", "project": "sample", "directory": "/work/retained",
        "machine": machine, "worktree_id": "profile",
        "transport": {"type": "ssh", "host": "reused-alias"},
    }
    assignment = helper.project([target], [session], {}, project="sample")["targets"][0]["assignment"]
    expected = machine != "foreign"
    assert assignment["status"] == ("assigned" if expected else "unknown")
    assert assignment["native_session_ids"] == (["original"] if expected else [])
    assert assignment["managed_session_ids"] == (["managed"] if expected else [])


def test_assignment_projection_scans_retained_sessions_once_for_unrelated_placements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = load(monkeypatch, "potential_targets")

    class CountedSessions(list[dict[str, Any]]):
        visits = 0

        def __iter__(self) -> Iterator[dict[str, Any]]:
            for session in super().__iter__():
                self.visits += 1
                yield session

    count = 64
    sessions = CountedSessions([{
        "session_id": f"managed-{index}", "native_session_id": f"native-{index}",
        "status": "stopped", "agent_name": f"owner-{index}", "project": "sample",
        "directory": f"/work/{index}", "worktree_id": f"workspace-{index}",
        "machine": "fixture", "transport": {"type": "local", "host": None},
    } for index in range(count)])
    targets = [{
        "kind": "worktree", "handle": f"workspace-{index}", "owner": f"owner-{index}",
        "project": "sample", "directory": f"/work/{index}", "machine": "fixture",
        "transport": {"type": "local", "host": None},
    } for index in range(count)] + [{
        "kind": "venue", "handle": f"container:venue-{index}", "project": "sample",
    } for index in range(count)]
    report = helper.project(targets, sessions, {}, project="sample")
    assert len(report["targets"]) == 2 * count
    for index, row in enumerate(report["targets"][:count]):
        assert row["assignment"]["native_session_ids"] == [f"native-{index}"]
    assert sessions.visits <= count


@pytest.mark.parametrize("kind,ready", [("local", True), ("ssh", True), ("ssh", False)])
def test_generic_profile_transport_does_not_require_a_workspace_or_ready_route(
    monkeypatch: pytest.MonkeyPatch, kind: str, ready: bool,
) -> None:
    helper = load(monkeypatch, "workspace_transport_identity")
    config = SimpleNamespace(
        managed=False, spawn_command=None, project=None,
        host=None if kind == "local" else "route", ssh_environment=None,
    )
    resolver = SimpleNamespace(
        agents={"profile": config}, _is_local_loopback_agent=lambda _config: False,
        resolve_ssh_environment=lambda *_args: (
            SimpleNamespace(ssh_ready=ready), SimpleNamespace(alias="alias-a"),
        ),
        _resolve_machine=lambda *_args: (
            SimpleNamespace(ssh_ready=ready),
            SimpleNamespace(alias="alias-a", shell="bash"),
        ),
    )
    expected = ("local", None) if kind == "local" else ("ssh", "alias-a")
    assert helper.profile_identity(resolver, "profile") == expected
    assert helper.identity(resolver, "profile") is None
    config.project = "sample"
    assert helper.identity(resolver, "profile") == (expected if kind == "local" or ready else None)


@pytest.mark.parametrize("project", [None, "sample"])
@pytest.mark.parametrize("ready", [False, True])
def test_ssh_transport_selects_the_launch_environment_without_route_admission(
    monkeypatch: pytest.MonkeyPatch, project: str | None, ready: bool,
) -> None:
    helper = load(monkeypatch, "workspace_transport_identity")
    config = SimpleNamespace(
        managed=False, spawn_command=None, project=project,
        host="remote", ssh_environment=None,
    )
    machine = SimpleNamespace(
        ssh_ready=ready,
        get_ssh_env=lambda _name: SimpleNamespace(alias="remote-windows"),
        get_spawnable_ssh_env=lambda _name: SimpleNamespace(alias="remote-posix"),
    )
    resolver = SimpleNamespace(
        agents={"profile": config}, _is_local_loopback_agent=lambda _config: False,
        resolve_ssh_environment=lambda *_args: (machine, machine.get_ssh_env(None)),
        _resolve_machine=lambda *_args: (machine, None),
    )
    expected = ("ssh", "remote-posix" if project is None else "remote-windows")
    assert helper.profile_identity(resolver, "profile") == expected
    assert helper.identity(resolver, "profile") == (expected if project and ready else None)


def test_project_transport_keeps_the_existing_resolved_environment_interface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = load(monkeypatch, "workspace_transport_identity")
    config = SimpleNamespace(
        managed=False, spawn_command=None, project="sample",
        host="remote", ssh_environment=None,
    )
    resolver = SimpleNamespace(
        agents={"profile": config}, _is_local_loopback_agent=lambda _config: False,
        resolve_ssh_environment=lambda *_args: (
            SimpleNamespace(ssh_ready=True), SimpleNamespace(alias="remote-project"),
        ),
    )
    assert helper.identity(resolver, "profile") == ("ssh", "remote-project")


def test_source_binding_retains_effective_login_without_route_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = load(monkeypatch, "workspace_transport_identity")
    config = SimpleNamespace(
        managed=False, spawn_command=None, project="sample", host="remote",
        ssh_environment=None, ssh_user="fallback-user",
    )
    machine = SimpleNamespace(key="fixture", ssh_ready=False)
    environment = SimpleNamespace(
        name="linux", alias="remote", user="selected-user", port=22, shell="bash",
    )
    resolver = SimpleNamespace(
        _is_local_loopback_agent=lambda _config: False,
        resolve_ssh_environment=lambda *_args: (machine, environment),
    )
    original = helper.configured_binding(resolver, config)
    config.ssh_user = "different-fallback"
    machine.ssh_ready = True
    assert helper.configured_binding(resolver, config) == original
    environment.user = "replacement-user"
    assert helper.configured_binding(resolver, config) != original
    environment.user = None
    fallback = helper.configured_binding(resolver, config)
    config.ssh_user = "next-fallback"
    assert helper.configured_binding(resolver, config) != fallback


def test_positive_history_remains_assigned_without_a_native_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = load(monkeypatch, "potential_targets")
    row = {
        "kind": "worktree", "handle": "workspace", "machine": "fixture",
        "project": "sample", "session_count": 2,
    }
    report = helper.project([row], [], {"history": {"complete": True}}, project="sample")
    assert report["targets"][0]["assignment"]["status"] == "assigned"
    assert report["targets"][0]["assignment"]["native_session_ids"] == []
    assert report["targets"][0]["allocation"]["behavior"] == "explicit-resume"
    assert report["targets"][0]["session_count"] == 2
    assert report["complete"] is True
    assert report["admission_checked"] is False
    assert helper.validate_report(report) is report


def test_scoped_venues_and_global_endpoints_do_not_leak_launch_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = load(monkeypatch, "potential_targets")
    targets = [
        {"kind": "venue", "handle": "container:sample", "namespace": "container",
         "project": "sample", "machine": "fixture", "supports_worktrees": True,
         "env": {"private": "do-not-project"}, "copilot_args": ["private"]},
        {"kind": "venue", "handle": "container:other", "namespace": "container",
         "project": "other", "machine": "fixture"},
        {"kind": "remote_acp", "handle": "remote-acp:shared", "namespace": "remote-acp",
         "global_scope": True, "projects": [], "endpoint": "private", "auth": "private"},
    ]
    report = helper.project(targets, [], {}, project="sample")
    assert [row["handle"] for row in report["targets"]] == [
        "container:sample", "remote-acp:shared",
    ]
    assert "private" not in repr(report)
    assert report["targets"][0]["allocation"] == {
        "behavior": "owner-defined", "admission": "required", "supports_worktrees": True,
    }
    assert len(helper.project(targets, [], {}, all_projects=True)["targets"]) == 3
    assert len(helper.project(
        targets, [], {}, project="sample", machine="fixture", namespace="container",
    )["targets"]) == 1
    with pytest.raises(ValueError, match="project"):
        helper.project(targets, [], {})


@pytest.mark.parametrize("state", ["ok", "failed", "uninitialized", "replaced"])
def test_passive_namespace_snapshot_does_not_refresh_or_relabel_stale_rows(
    monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    helper = load(monkeypatch, "agent_roster_passive")
    provider = object()
    entry = SimpleNamespace(
        provider_ref=object() if state == "replaced" else provider,
        state=state, rows=[{"name": "container:retained", "env": {"private": "value"}}],
        last_refreshed_monotonic=50.0,
    )
    report = helper.snapshot(
        {"container": provider}, {"container": entry},
        discovery_ok_at=50.0, discovery_ever_ok=True, deadline=30.0, now=100.0,
    )
    assert report["complete"] is False
    evidence = report["sources"]["container"]
    assert evidence["freshness"] != "fresh"
    assert evidence["complete"] is False
    assert len(report["rows"]) == (0 if state in {"replaced", "uninitialized"} else 1)
    assert "private" not in repr(report)
    assert len(entry.rows) == 1


@pytest.mark.parametrize("discovered", [False, True])
def test_empty_provider_set_is_not_complete_before_discovery(
    monkeypatch: pytest.MonkeyPatch, discovered: bool,
) -> None:
    helper = load(monkeypatch, "agent_roster_passive")
    report = helper.snapshot(
        {}, {}, discovery_ok_at=90.0 if discovered else None,
        discovery_ever_ok=discovered, deadline=30.0, now=100.0,
    )
    assert report["complete"] is discovered
    assert report["rows"] == []


def test_cached_reader_uses_retained_fields_without_active_owner_methods(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = load(monkeypatch, "agent_roster_passive")
    provider = object()

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("active discovery")

    cache = SimpleNamespace(
        resolver=SimpleNamespace(namespace_resolvers={"container": provider}),
        _entries={}, _discovery_ok_at=None, _discovery_ever_ok=False,
        _freshness_deadline=30.0, get_snapshot=forbidden, _maybe_refresh_discovery=forbidden,
    )
    observed = helper.cached_snapshot(cache)
    assert observed["complete"] is False and observed["rows"] == []
    assert observed["sources"]["container"]["state"] == "uninitialized"
    assert cache._entries == {} and cache._discovery_ok_at is None


@pytest.mark.parametrize("state,now", [("ok", 100.0), ("failed", 100.0), ("ok", 150.0)])
def test_frozen_namespace_rows_retain_observation_age_without_an_active_reader(
    monkeypatch: pytest.MonkeyPatch, state: str, now: float,
) -> None:
    helper = load(monkeypatch, "agent_roster_passive")
    payload: dict[str, Any] = {
        "schema": 1, "freshness_seconds": 30.0, "discovery_at": 90.0,
        "entries": {"container": {
            "state": state, "rows": [{"name": "container:retained", "env": {"private": "value"}}],
            "refreshed_at": 90.0,
        }},
    }
    report = helper.frozen_snapshot({"container": object()}, payload, now=now)
    assert report["complete"] is (state == "ok" and now == 100.0)
    assert report["sources"]["container"]["age_seconds"] == now - 90.0
    assert report["rows"][0]["name"] == "container:retained"
    assert "private" not in repr(report)
    assert payload["entries"]["container"]["refreshed_at"] == 90.0


def test_unsupported_roster_shape_is_explicitly_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = load(monkeypatch, "agent_roster_passive")
    report = helper.cached_snapshot(SimpleNamespace(resolver=object()))
    assert report["complete"] is False
    assert report["rows"] == [] and report["reason"] == "cache-unsupported"


def test_fresh_namespace_snapshot_retains_original_age_and_only_selected_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = load(monkeypatch, "agent_roster_passive")
    provider = object()
    report = helper.snapshot(
        {"container": provider}, {"container": SimpleNamespace(
            provider_ref=provider, state="ok", last_refreshed_monotonic=90.0,
            rows=[{"name": "container:venue", "projects": ["sample"],
                   "supports_worktrees": True, "env": {"private": "do-not-project"}}],
        )}, discovery_ok_at=90.0, discovery_ever_ok=True, deadline=30.0, now=100.0,
    )
    assert report["complete"] is True
    assert report["sources"]["container"]["age_seconds"] == 10.0
    assert report["rows"][0]["projects"] == ["sample"]
    assert "private" not in repr(report)


@pytest.mark.parametrize("field", ["version", "kind", "status", "behavior", "sources", "complete"])
def test_invalid_provider_report_never_becomes_confirmed_placement_evidence(
    monkeypatch: pytest.MonkeyPatch, field: str,
) -> None:
    helper = load(monkeypatch, "potential_targets")
    report = helper.project([{
        "kind": "agent", "handle": "profile", "global_scope": True,
    }], [], {"configured": {"complete": True}}, all_projects=True)
    if field == "version":
        report["version"] = True
    elif field == "kind":
        report["targets"][0]["kind"] = []
    elif field == "status":
        report["targets"][0]["assignment"]["status"] = []
    elif field == "behavior":
        report["targets"][0]["allocation"]["behavior"] = []
    elif field == "sources":
        report["sources"]["configured"] = []
    else:
        report["complete"] = False
    with pytest.raises(ValueError, match="unconfirmed"):
        helper.validate_report(report)
