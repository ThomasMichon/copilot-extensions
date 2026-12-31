"""Partial-inventory isolation for known local bridges and exact routes (#17919)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge import __main__ as cli
from agent_bridge import bridge_declared_fleet, bridge_fleet_inventory, bridge_inventory
from agent_bridge.bridge_inventory import BridgeSelectionError, project_bridges
from agent_bridge.bridge_uuid_resolution import resolve_uuid_inventory, resolve_uuid_observations
from agent_bridge.client import BridgeClient, BridgeClientError
from agent_bridge.protocol import HTTP_PROTOCOL_VERSION
from agent_bridge.routes.sessions import router as sessions_router
from agent_bridge.session_manager import Session
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget
from agent_bridge.worktree_native_resume import router as resume_router

UUID_LOCAL = "00000000-0000-4000-8000-000000000101"
UUID_REMOTE = "00000000-0000-4000-8000-000000000102"
UUID_UNKNOWN = "00000000-0000-4000-8000-000000000199"


def _fresh_snap(budget: float = 60.0) -> dict[str, Any]:
    return {
        "availability": "available",
        "state": "within_budget",
        "health": "healthy",
        "age_seconds": 1.0,
        "budget_s": budget,
    }


def _stale_snap(budget: float = 30.0) -> dict[str, Any]:
    return {
        "availability": "available",
        "state": "exceeded",
        "health": "degraded",
        "age_seconds": 120.0,
        "budget_s": budget,
    }


def _local_sources(*, worktrees_stale: bool = False, extension_stale: bool = False) -> dict[str, Any]:
    return {
        "managed": _fresh_snap(),
        "session_host": _fresh_snap(),
        "standalone_session_host": {"availability": "unavailable", "reason": "host_metadata_unconfirmed"}
        if worktrees_stale
        else _fresh_snap(),
        "extension": _stale_snap() if extension_stale else _fresh_snap(),
        "worktrees": {
            "completeness": "incomplete" if worktrees_stale else "complete",
            "freshness": "stale" if worktrees_stale else "fresh",
            "sources": {"demo": _stale_snap() if worktrees_stale else _fresh_snap()},
        },
    }


def _bridge_row(
    session_id: str | None,
    *,
    handle: str = "wt-a",
    worktree_id: str | None = "wt-a",
    project: str | None = "demo",
    machine: str | None = "host-a",
    namespace: str = "local",
    managed_id: str | None = None,
    registered_id: str | None = None,
    retained_managed_id: str | None = None,
    status: str = "running",
    live: bool | None = True,
    sources: list[str] | None = None,
    host: str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "handle": handle,
        "worktree_id": worktree_id,
        "session_id": session_id,
        "managed_session_id": managed_id,
        "registered_session_id": registered_id,
        "retained_managed_session_id": retained_managed_id,
        "observed_session_ids": [session_id] if session_id else [],
        "identity_aliases": [managed_id] if managed_id else [],
        "project": project,
        "machine": machine,
        "namespace": namespace,
        "directory": "/work/wt-a" if worktree_id else None,
        "status": status,
        "live": live,
        "control": "registered" if (managed_id or registered_id) else "unavailable",
        "control_reason": None if (managed_id or registered_id) else "not_running",
        "sources": sources if sources is not None else (["managed"] if managed_id else ["extension"]),
    }
    if host:
        row["route"] = {"host": host, "handle": managed_id or registered_id or handle}
    return row


def test_declared_bridge_routes_ignores_degraded_optional_namespaces_but_keeps_machine_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import potential_target_inventory

    local_env = SimpleNamespace(name="linux", alias="host-a")
    remote_env = SimpleNamespace(name="linux", alias="host-b")
    resolver = SimpleNamespace(
        _local_machine=SimpleNamespace(key="host-a", ssh_environments=(local_env,)),
        _local_platform="linux",
        machines={
            "host-a": SimpleNamespace(key="host-a", ssh_environments=(local_env,), ssh_ready=True),
            "host-b": SimpleNamespace(key="host-b", ssh_environments=(remote_env,), ssh_ready=True),
        },
        topology_errors=(),
        namespace_resolvers={"container": object()},
    )
    state = SimpleNamespace(resolver=resolver, agent_roster_cache=None)

    def fail_if_consulted(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("declared_bridge_routes must never consult optional namespace roster")

    monkeypatch.setattr(potential_target_inventory, "_namespaces", fail_if_consulted)
    routes, unavailable = bridge_declared_fleet.declared_bridge_routes(state, [])
    assert routes == ["host-a", "host-b"]
    assert unavailable == {}

    # Topology errors and unready declared machines still surface in route-only view.
    degraded_resolver = SimpleNamespace(
        _local_machine=SimpleNamespace(key="host-a", ssh_environments=(local_env,)),
        _local_platform="linux",
        machines={
            "host-a": SimpleNamespace(key="host-a", ssh_environments=(local_env,), ssh_ready=True),
            "host-b": SimpleNamespace(key="host-b", ssh_environments=(remote_env,), ssh_ready=False),
        },
        topology_errors=("broken-topology",),
        namespace_resolvers={"container": object()},
    )
    routes_bad, unavailable_bad = bridge_declared_fleet.declared_bridge_routes(
        SimpleNamespace(resolver=degraded_resolver), [],
    )
    assert routes_bad == ["host-a"]
    assert unavailable_bad["topology"]["reason"] == "declared_topology_incomplete"
    assert unavailable_bad["host-b"]["reason"] == "declared_route_not_ready"

    # declared_sources keeps optional provider diagnostics unchanged for fleet listing.
    monkeypatch.setattr(
        potential_target_inventory,
        "_namespaces",
        lambda _s, _r: (
            [{"handle": "container:box-1", "namespace": "container", "machine": None, "observation": {}, "declared_state": "running"}],
            {"complete": False, "sources": {"container": {"complete": False, "state": "error"}}},
        ),
    )
    fleet_routes, fleet_unavail, fleet_providers = bridge_declared_fleet.declared_sources(state, [])
    assert fleet_routes == ["host-a", "host-b"]
    assert fleet_unavail["container:box-1"]["reason"] == "provider_bridge_route_unavailable"
    assert fleet_providers["complete"] is False


@pytest.mark.asyncio
async def test_uuid_resolution_ignores_degraded_optional_namespace_and_resolves_healthy_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import potential_target_inventory

    local_env = SimpleNamespace(name="linux", alias="host-a")
    remote_env = SimpleNamespace(name="linux", alias="host-b")
    resolver = SimpleNamespace(
        _local_machine=SimpleNamespace(key="host-a", ssh_environments=(local_env,)),
        _local_platform="linux",
        machines={
            "host-a": SimpleNamespace(key="host-a", ssh_environments=(local_env,), ssh_ready=True),
            "host-b": SimpleNamespace(key="host-b", ssh_environments=(remote_env,), ssh_ready=True),
        },
        topology_errors=(),
        namespace_resolvers={"container": object()},
    )

    def fail_if_consulted(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("optional namespace provider must not be consulted")

    monkeypatch.setattr(potential_target_inventory, "_namespaces", fail_if_consulted)

    async def fake_local(_req: Any, **_kw: Any) -> dict[str, Any]:
        return {
            "version": 1,
            "identity_version": 3,
            "host": "host-a",
            "complete": True,
            "complete_strict": True,
            "source_freshness_version": 1,
            "freshness_sample_offset_s": 0.0,
            "sources": _local_sources(),
            "bridges": [],
        }

    async def fake_observe(_req: Any, hosts: list[str], **_kw: Any) -> dict[str, dict[str, Any]]:
        assert hosts == ["host-b"]
        return {
            "host-b": {
                "version": 1,
                "identity_version": 3,
                "availability": "available",
                "complete": True,
                "complete_strict": True,
                "identity_complete": True,
                "retained_complete": True,
                "source_freshness_version": 1,
                "freshness_sample_offset_s": 0.0,
                "sources": _local_sources(),
                "bridges": [_bridge_row(UUID_REMOTE, host="host-b", machine="host-b", registered_id=UUID_REMOTE)],
            }
        }

    monkeypatch.setattr(bridge_inventory, "inventory", fake_local)
    monkeypatch.setattr(bridge_fleet_inventory, "_observe_hosts", fake_observe)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(resolver=resolver)))

    # Federated bare-UUID resolves cleanly on healthy peer despite registered optional namespace.
    resolved = await resolve_uuid_inventory(req, UUID_REMOTE)
    assert resolved["local"] is False
    assert resolved["resolved_host"] == "host-b"
    assert resolved["complete_strict"] is True

    # Explicit --host healthy peer resolves cleanly without touching other hosts or namespaces.
    pinned = await resolve_uuid_inventory(req, UUID_REMOTE, host="host-b")
    assert pinned["local"] is False
    assert pinned["resolved_host"] == "host-b"
    assert pinned["complete_strict"] is True

    # Standalone topology with configured local machine and optional namespace uses bounded local_only=True.
    standalone_calls: list[bool] = []

    async def standalone_local(_req: Any, *, local_only: bool = False, **_kw: Any) -> dict[str, Any]:
        standalone_calls.append(local_only)
        return {
            "version": 1,
            "identity_version": 3,
            "host": "host-a",
            "complete": True,
            "complete_strict": True,
            "source_freshness_version": 1,
            "freshness_sample_offset_s": 0.0,
            "sources": _local_sources(),
            "bridges": [_bridge_row(UUID_LOCAL, registered_id=UUID_LOCAL, live=True)],
        }

    monkeypatch.setattr(bridge_inventory, "inventory", standalone_local)
    standalone_resolver = SimpleNamespace(
        _local_machine=SimpleNamespace(key="host-a", ssh_environments=(local_env,)),
        _local_platform="linux",
        machines={},
        topology_errors=(),
        namespace_resolvers={"container": object()},
    )
    standalone_req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(resolver=standalone_resolver)))
    standalone_res = await resolve_uuid_inventory(standalone_req, UUID_LOCAL)
    assert standalone_res["local"] is True
    assert standalone_calls == [True]


@pytest.mark.asyncio
async def test_uuid_resolution_resolves_fresh_active_local_owners_under_degraded_remote_fleet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_env = SimpleNamespace(name="linux", alias="host-a")
    remote_env = SimpleNamespace(name="linux", alias="host-b")
    resolver = SimpleNamespace(
        _local_machine=SimpleNamespace(key="host-a", ssh_environments=(local_env,)),
        _local_platform="linux",
        machines={
            "host-a": SimpleNamespace(key="host-a", ssh_environments=(local_env,), ssh_ready=True),
            "host-b": SimpleNamespace(key="host-b", ssh_environments=(remote_env,), ssh_ready=True),
        },
        topology_errors=(),
        namespace_resolvers={},
    )
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(resolver=resolver)))

    async def unreachable_remote(_req: Any, hosts: list[str], **_kw: Any) -> dict[str, dict[str, Any]]:
        return {
            host: {"availability": "unavailable", "reason": "carrier_unavailable", "complete": False}
            for host in hosts
        }

    monkeypatch.setattr(bridge_fleet_inventory, "_observe_hosts", unreachable_remote)

    # 1. Active local managed container session (stale worktrees + degraded remote host).
    for row in (
        _bridge_row(
            UUID_LOCAL, handle="mgd-1", worktree_id=None, project=None,
            machine=None, namespace="container", managed_id="mgd-1",
            status="retained", live=None, sources=["managed"],
        ),
        _bridge_row(
            UUID_LOCAL, handle="wt-mux", worktree_id="wt-mux", project="demo",
            machine="host-a", namespace="local", registered_id=UUID_LOCAL,
            status="running", live=True, sources=["extension"],
        ),
        _bridge_row(
            UUID_LOCAL, handle="sh-1", worktree_id=None, project="demo",
            machine="host-a", namespace="local", status="running", live=True,
            sources=["session_host"],
        ),
    ):
        async def fake_local(_req: Any, _row: dict[str, Any] = row, **_kw: Any) -> dict[str, Any]:
            return {
                "version": 1,
                "identity_version": 3,
                "host": "host-a",
                "complete": False,
                "complete_strict": False,
                "source_freshness_version": 1,
                "freshness_sample_offset_s": 0.0,
                "sources": _local_sources(worktrees_stale=True),
                "bridges": [_row],
            }

        monkeypatch.setattr(bridge_inventory, "inventory", fake_local)
        res = await resolve_uuid_inventory(req, UUID_LOCAL)
        assert res["local"] is True
        assert res["resolved_host"] is None
        assert res["bridge"]["session_id"] == UUID_LOCAL
        assert res["complete"] is False
        assert res["complete_strict"] is False

    # 2. Unknown UUID still fails closed with 503 when remote fleet is degraded.
    with pytest.raises(BridgeSelectionError) as unknown_err:
        await resolve_uuid_inventory(req, UUID_UNKNOWN)
    assert (unknown_err.value.status, unknown_err.value.reason) == (503, "bridge_inventory_incomplete")

    # 3. Stale extension source cannot confirm a registered local owner -> 503.
    async def stale_ext_local(_req: Any, **_kw: Any) -> dict[str, Any]:
        return {
            "version": 1,
            "identity_version": 3,
            "host": "host-a",
            "complete": False,
            "complete_strict": False,
            "source_freshness_version": 1,
            "freshness_sample_offset_s": 0.0,
            "sources": _local_sources(extension_stale=True),
            "bridges": [_bridge_row(UUID_LOCAL, registered_id=UUID_LOCAL, live=True)],
        }

    monkeypatch.setattr(bridge_inventory, "inventory", stale_ext_local)
    with pytest.raises(BridgeSelectionError) as stale_err:
        await resolve_uuid_inventory(req, UUID_LOCAL)
    assert (stale_err.value.status, stale_err.value.reason) == (503, "bridge_inventory_incomplete")

    # 4. Dormant retained-only, retained-expanded known-dead managed (live=False),
    #    and passive worktree-only local matches fail closed -> 503.
    for non_active_row in (
        _bridge_row(UUID_LOCAL, retained_managed_id="old-mgd", status="dormant", live=False, sources=["managed"]),
        _bridge_row(UUID_LOCAL, managed_id="dead-mgd", status="dormant", live=False, sources=["managed"]),
        _bridge_row(UUID_LOCAL, status="retained", live=None, sources=["worktrees"]),
    ):
        with pytest.raises(BridgeSelectionError) as passive_err:
            resolve_uuid_observations(
                UUID_LOCAL,
                [("host-a", True, {"bridges": [non_active_row]})],
                complete_strict=False,
                sources={"local": _local_sources()},
                allow_local_active_fallback=True,
            )
        assert (passive_err.value.status, passive_err.value.reason) == (503, "bridge_inventory_incomplete")

    # 4b. Reachable v2 peer failing _observe_hosts() with 426 unsupported_version
    #     must set remote_missing_retained and fail closed -> 503 even with fresh local owner.
    from agent_bridge.remote_errors import RemoteBridgeError

    async def fake_v2_426_peer(host: str, *, include_retained_managed: bool = False) -> dict[str, Any]:
        assert host == "host-b"
        if include_retained_managed:
            raise RemoteBridgeError(
                426,
                "unsupported_version",
                "v2 peer does not support retained managed inventory",
                details={"required_version": 3, "hosting_version": 2},
            )
        raise AssertionError("expected include_retained_managed=True")

    async def fresh_local_owner(_req: Any, **_kw: Any) -> dict[str, Any]:
        return {
            "version": 1,
            "identity_version": 3,
            "host": "host-a",
            "complete": True,
            "complete_strict": True,
            "source_freshness_version": 1,
            "freshness_sample_offset_s": 0.0,
            "sources": _local_sources(),
            "bridges": [_bridge_row(UUID_LOCAL, registered_id=UUID_LOCAL, live=True)],
        }

    monkeypatch.setattr(bridge_inventory, "inventory", fresh_local_owner)
    monkeypatch.undo()
    monkeypatch.setattr(bridge_inventory, "inventory", fresh_local_owner)
    v2_req = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=resolver,
                remote_operations=SimpleNamespace(bridge_inventory=fake_v2_426_peer),
            )
        )
    )
    with pytest.raises(BridgeSelectionError) as v2_err:
        await resolve_uuid_inventory(v2_req, UUID_LOCAL)
    assert (v2_err.value.status, v2_err.value.reason) == (503, "bridge_inventory_incomplete")

    # 5. Remote-only match under incomplete fleet still fails closed -> 503.
    with pytest.raises(BridgeSelectionError) as remote_err:
        resolve_uuid_observations(
            UUID_REMOTE,
            [("host-b", False, {"bridges": [_bridge_row(UUID_REMOTE, host="host-b", machine="host-b", registered_id=UUID_REMOTE)]})],
            complete_strict=False,
            sources={"local": _local_sources()},
            allow_local_active_fallback=True,
        )
    assert (remote_err.value.status, remote_err.value.reason) == (503, "bridge_inventory_incomplete")

    # 6. Conflict between local active owner and reachable remote owner -> 409 even when another host is down.
    with pytest.raises(BridgeSelectionError) as conflict_err:
        resolve_uuid_observations(
            UUID_LOCAL,
            [
                ("host-a", True, {"bridges": [_bridge_row(UUID_LOCAL, registered_id=UUID_LOCAL, live=True)]}),
                ("host-b", False, {"bridges": [_bridge_row(UUID_LOCAL, host="host-b", machine="host-b", worktree_id="wt-b", registered_id=UUID_LOCAL, live=True)]}),
            ],
            complete_strict=False,
            sources={"local": _local_sources()},
            allow_local_active_fallback=True,
        )
    assert (conflict_err.value.status, conflict_err.value.reason) == (409, "ambiguous_bridge_selector")


def test_starting_and_unconfirmed_managed_anchor_projection_preserves_live_and_terminal_semantics() -> None:
    sources = {
        "managed": {"availability": "available"},
        "session_host": {"availability": "available"},
        "extension": {"availability": "available"},
        "worktrees": {"completeness": "incomplete", "freshness": "stale"},
    }

    def managed_item(
        sid: str, *, status: str, session_live: bool | None, acp_id: str | None = None, read_only: bool = False,
    ) -> dict[str, Any]:
        return {
            "kind": "managed",
            "handle": sid,
            "sources": ["managed"],
            "session": {
                "session_id": sid,
                "agent_name": "container:example-box",
                "acp_session_id": acp_id,
                "durable_session_id": acp_id or sid,
                "project": None,
                "worktree_id": None,
                "target_type": "command",
                "target_host": None,
                "target_dir": None,
                "status": status,
                "liveness": None,
                "session_live": session_live,
                "read_only": read_only,
            },
        }

    # Starting container anchor before native ID assignment stays visible, but not --live/--active.
    starting_no_native = managed_item("mgd-start-1", status="starting", session_live=False, acp_id=None)
    unconfirmed_idle = managed_item("mgd-idle-unk", status="idle", session_live=None, acp_id=UUID_LOCAL)
    dead_idle = managed_item("mgd-idle-dead", status="idle", session_live=False, acp_id=UUID_REMOTE)
    stopped = managed_item("mgd-stopped", status="stopped", session_live=False, acp_id=UUID_REMOTE)
    readonly_starting = managed_item("mgd-ro", status="starting", session_live=False, read_only=True)

    report = project_bridges(
        [starting_no_native, unconfirmed_idle, dead_idle, stopped, readonly_starting],
        sources,
    )
    handles = {row["handle"]: row for row in report["bridges"]}
    assert set(handles) == {"mgd-start-1", "mgd-idle-unk"}
    assert handles["mgd-start-1"]["managed_session_id"] == "mgd-start-1"
    assert handles["mgd-start-1"]["session_id"] is None
    assert handles["mgd-start-1"]["live"] is None
    assert handles["mgd-start-1"]["status"] == "retained"
    assert handles["mgd-idle-unk"]["session_id"] == UUID_LOCAL
    assert handles["mgd-idle-unk"]["live"] is None

    # --live and --active must exclude unconfirmed/starting anchors.
    assert project_bridges([starting_no_native, unconfirmed_idle], sources, live=True)["bridges"] == []
    assert project_bridges([starting_no_native, unconfirmed_idle], sources, active=True)["bridges"] == []


@pytest.mark.asyncio
async def test_inferred_cwd_project_resolves_projectless_local_managed_id_across_show_read_send_and_keyed_send(
    session_manager: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_db: Any,
) -> None:
    from agent_bridge import target_inventory

    manager = session_manager
    target = SpawnTarget(type="command", spawn_command=["echo", "hi"], container={"name": "example-box"})
    starting_session = Session("mgd-a1b2c3d4", "container-box", target, agent_name="container:example-box")
    starting_session.status = SessionStatus.STARTING
    starting_session.acp_session_id = None
    tmp_db.create_session(
        session_id=starting_session.session_id,
        name=starting_session.name,
        agent_name=starting_session.agent_name,
        caller_id=None,
        target_dir=None,
        target_type="command",
        status="starting",
        now=starting_session.created_at,
        target_json=target.to_json(),
        acp_session_id=None,
    )
    manager._sessions[starting_session.session_id] = starting_session

    app = FastAPI()
    app.state.session_manager = manager
    app.state.resolver = SimpleNamespace(_local_machine=SimpleNamespace(key="host-a"), agents={})
    app.include_router(sessions_router)
    app.include_router(resume_router)

    async def degraded_targets(_req: Any, **_kw: Any) -> dict[str, Any]:
        return {
            "version": 1,
            "targets": [],
            "sources": {
                "managed": _fresh_snap(),
                "session_host": _fresh_snap(),
                "standalone_session_host": {"availability": "unavailable", "reason": "host_metadata_unconfirmed"},
                "extension": _fresh_snap(),
                "worktrees": {
                    "completeness": "incomplete",
                    "freshness": "stale",
                    "complete_strict": False,
                    "diagnostic": "source-circuit-open",
                },
            },
        }

    monkeypatch.setattr(target_inventory, "inventory", degraded_targets)
    client = BridgeClient("http://fixture.invalid", "fixture")

    with TestClient(app) as api:
        def request(method: str, path: str, body: Any = None, **options: Any) -> Any:
            if path == "/health":
                return {
                    "protocol_version": HTTP_PROTOCOL_VERSION,
                    "min_protocol_version": 1,
                    "capabilities": {
                        "bridge_inventory": 3,
                        "durable_managed_messages": 1,
                        "result_native_identity": 1,
                    },
                }
            response = api.request(method, path, json=body, params=options.get("params"))
            if response.is_error:
                raise BridgeClientError(response.status_code, response.json().get("detail"))
            return response.json()

        monkeypatch.setattr(client, "_request", request)
        monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)
        monkeypatch.setattr(cli, "_PROJECT_OVERRIDE", None)
        monkeypatch.setattr(cli, "_sender_repo", lambda: cli._PROJECT_OVERRIDE or "harness-repo")
        monkeypatch.setattr(cli, "_caller_id_for", lambda _args: None)

        # 1. Before native ID assignment: show resolves the projectless starting managed ID
        #    from inferred CWD project even while remote/worktree discovery is incomplete.
        cli.main(["show", "mgd-a1b2c3d4", "--json"])
        shown = json.loads(capsys.readouterr().out)
        assert shown["bridge"]["managed_session_id"] == "mgd-a1b2c3d4"
        assert shown["bridge"]["session_id"] is None

        # Before native ID assignment: send and read refuse cleanly (not 503 incomplete).
        with pytest.raises(SystemExit) as send_early:
            cli.main(["--json", "send", "mgd-a1b2c3d4", "hello"])
        assert send_early.value.code == 69
        early_payload = json.loads(capsys.readouterr().out)
        assert early_payload["reason"] == "bridge_send_unavailable"

        with pytest.raises(SystemExit) as read_early:
            cli.main(["--json", "read", "mgd-a1b2c3d4"])
        assert read_early.value.code == 1
        assert "bridge_observation_unavailable" in capsys.readouterr().err

        # 2. Explicit --project must NOT fall back to projectless managed sessions.
        with pytest.raises(SystemExit) as explicit_proj:
            cli.main(["--project", "unrelated", "--json", "send", "mgd-a1b2c3d4", "hello"])
        assert explicit_proj.value.code == 69
        assert json.loads(capsys.readouterr().out)["reason"] == "bridge_inventory_incomplete"

        # 3. Unknown ID still fails closed with 503 bridge_inventory_incomplete.
        with pytest.raises(SystemExit) as unknown_send:
            cli.main(["--json", "send", "no-such-session", "hello"])
        assert unknown_send.value.code == 69
        assert json.loads(capsys.readouterr().out)["reason"] == "bridge_inventory_incomplete"

        # 4. Once native ID is assigned while starting, show, ordinary send, and keyed send
        #    all resolve the exact projectless local managed ID from inferred CWD project.
        starting_session.acp_session_id = UUID_LOCAL
        tmp_db.update_session_acp_id(starting_session.session_id, UUID_LOCAL)

        cli.main(["--json", "send", "mgd-a1b2c3d4", "queued startup prompt", "--idempotency-key", "k-ord"])
        sent = json.loads(capsys.readouterr().out)
        assert sent["outcome"] == "queued"
        assert sent["session_id"] == "mgd-a1b2c3d4"

        # Keyed convergence send (--key) uses the same fallback path cleanly while
        # preserving legacy routing fingerprints (no project_explicit key) across upgrades.
        import argparse
        from agent_bridge.cli_convergence import _effective_send_routing

        legacy_routing = _effective_send_routing(
            argparse.Namespace(target="mgd-a1b2c3d4", bridge=None, host=None, kind=None, delivery=None),
            cli,
        )
        assert "project_explicit" not in legacy_routing

        cli.main(["--json", "send", "mgd-a1b2c3d4", "keyed startup prompt", "--key", "k-conv"])
        keyed = json.loads(capsys.readouterr().out)
        assert keyed["outcome"] == "queued"
        assert keyed["session_id"] == "mgd-a1b2c3d4"

        # Unchanged inferred-project retry replays the saved receipt cleanly.
        cli.main(["--json", "send", "mgd-a1b2c3d4", "keyed startup prompt", "--key", "k-conv"])
        replayed = json.loads(capsys.readouterr().out)
        assert replayed["outcome"] == "queued"
        assert replayed["session_id"] == "mgd-a1b2c3d4"

        # Retrying the same --key with explicit --project harness-repo must NOT replay
        # the pinned projectless managed session from inferred CWD scope.
        with pytest.raises(SystemExit) as explicit_retry:
            cli.main([
                "--project", "harness-repo", "--json", "send",
                "mgd-a1b2c3d4", "keyed startup prompt", "--key", "k-conv",
            ])
        assert explicit_retry.value.code == 69
        assert json.loads(capsys.readouterr().out)["reason"] == "bridge_inventory_incomplete"

        # Keyed send preserves typed bridge_inventory_incomplete instead of generic unavailable.
        with pytest.raises(SystemExit) as keyed_unknown:
            cli.main(["--json", "send", "no-such-session", "hello", "--key", "k-unk"])
        assert keyed_unknown.value.code == 69
        assert json.loads(capsys.readouterr().out)["reason"] == "bridge_inventory_incomplete"

        # Synchronized race: explicit --project retry passes pre-acquire check while a
        # concurrent inferred-project send holds the reservation, then completes with a
        # projectless_managed_fallback pin before acquire_or_wait returns; explicit retry
        # must still refuse and never replay the projectless receipt.
        from agent_bridge._bridge_key_ledger import BridgeKeyLedger

        orig_acquire = BridgeKeyLedger.acquire_or_wait
        race_injected = False

        def acquire_simulating_concurrent_inferred_commit(
            self: BridgeKeyLedger,
            scope: str,
            key: str,
            request_fingerprint: str,
            *,
            reconcile_fn: Any = None,
        ) -> tuple[str | None, dict[str, Any] | None]:
            nonlocal race_injected
            if key == "k-race" and not race_injected:
                race_injected = True
                tok, _ = orig_acquire(self, scope, key, request_fingerprint)
                assert tok is not None
                self.record_admission_identity(
                    scope,
                    key,
                    tok,
                    {
                        "kind": "bridge",
                        "bridge_row": {
                            "session_id": UUID_LOCAL,
                            "managed_session_id": "mgd-a1b2c3d4",
                            "project": None,
                        },
                        "projectless_managed_fallback": True,
                    },
                )
                self.complete(scope, key, tok, {"outcome": "queued", "session_id": "mgd-a1b2c3d4"})
                return None, {"outcome": "queued", "session_id": "mgd-a1b2c3d4"}
            return orig_acquire(self, scope, key, request_fingerprint, reconcile_fn=reconcile_fn)

        monkeypatch.setattr(
            BridgeKeyLedger, "acquire_or_wait", acquire_simulating_concurrent_inferred_commit,
        )
        with pytest.raises(SystemExit) as race_refused:
            cli.main([
                "--project", "harness-repo", "--json", "send",
                "mgd-a1b2c3d4", "race prompt", "--key", "k-race",
            ])
        assert race_refused.value.code == 69
        assert race_injected is True
        assert json.loads(capsys.readouterr().out)["reason"] == "bridge_inventory_incomplete"

        # Uncertain-outcome variant: explicit --project retry acquires a reservation via
        # retry_via_receiver after a concurrent inferred-project send leaves an uncertain
        # outcome; refusing must release with preserve_identity=True so the original
        # pinned admission identity stays intact for a later inferred-project retry.
        uncertain_scope_holder: list[str] = []

        def acquire_simulating_uncertain_retry(
            self: BridgeKeyLedger,
            scope: str,
            key: str,
            request_fingerprint: str,
            *,
            reconcile_fn: Any = None,
        ) -> tuple[str | None, dict[str, Any] | None]:
            if key == "k-uncertain" and not uncertain_scope_holder:
                uncertain_scope_holder.append(scope)
                tok, _ = orig_acquire(self, scope, key, request_fingerprint)
                assert tok is not None
                self.record_admission_identity(
                    scope,
                    key,
                    tok,
                    {
                        "kind": "bridge",
                        "bridge_row": {
                            "session_id": UUID_LOCAL,
                            "managed_session_id": "mgd-a1b2c3d4",
                            "project": None,
                        },
                        "projectless_managed_fallback": True,
                    },
                )
                return tok, None
            return orig_acquire(self, scope, key, request_fingerprint, reconcile_fn=reconcile_fn)

        monkeypatch.setattr(
            BridgeKeyLedger, "acquire_or_wait", acquire_simulating_uncertain_retry,
        )
        with pytest.raises(SystemExit) as uncertain_refused:
            cli.main([
                "--project", "harness-repo", "--json", "send",
                "mgd-a1b2c3d4", "uncertain prompt", "--key", "k-uncertain",
            ])
        assert uncertain_refused.value.code == 69
        assert uncertain_scope_holder
        assert json.loads(capsys.readouterr().out)["reason"] == "bridge_inventory_incomplete"
        preserved = BridgeKeyLedger().get_admission_identity(uncertain_scope_holder[0], "k-uncertain")
        assert preserved is not None
        assert preserved.get("projectless_managed_fallback") is True
        assert (preserved.get("bridge_row") or {}).get("managed_session_id") == "mgd-a1b2c3d4"


def test_projectless_managed_fallback_refuses_collisions_and_non_managed_handles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = BridgeClient("http://fixture.invalid", "fixture")

    def make_request(
        bridges: list[dict[str, Any]],
        *,
        retained_bridges: list[dict[str, Any]] | None = None,
        inventory_version: int = 3,
        managed_source: dict[str, Any] | None = None,
        source_freshness_version: int | None = None,
    ) -> Any:
        def _req(method: str, path: str, body: Any = None, **options: Any) -> Any:
            if path == "/health":
                return {
                    "protocol_version": HTTP_PROTOCOL_VERSION,
                    "capabilities": {"bridge_inventory": inventory_version},
                }
            params = options.get("params") or {}
            retained = params.get("include_retained_managed") == "true"
            rows = retained_bridges if retained and retained_bridges is not None else bridges
            report: dict[str, Any] = {
                "version": 1,
                "identity_version": 3 if retained else 2,
                "complete": False,
                "complete_strict": False,
                "sources": {
                    "managed": managed_source if managed_source is not None else _fresh_snap(),
                },
                "bridges": rows,
            }
            if source_freshness_version is not None:
                report["source_freshness_version"] = source_freshness_version
                report["freshness_sample_offset_s"] = 0.0
            return report
        return _req

    # Collision with another row matching the same handle -> 409 ambiguity.
    monkeypatch.setattr(
        client,
        "_request",
        make_request([
            _bridge_row(UUID_LOCAL, handle="shared-id", worktree_id=None, project=None, managed_id="shared-id"),
            _bridge_row(UUID_REMOTE, handle="shared-id", worktree_id="shared-id", project="other", registered_id=UUID_REMOTE),
        ]),
    )
    with pytest.raises(BridgeSelectionError) as ambig:
        client.resolve_projectless_managed_bridge("shared-id")
    assert (ambig.value.status, ambig.value.reason) == (409, "ambiguous_bridge_selector")

    # Collision against a stopped/retained anchor in another project (visible only on retained pass) -> 409.
    active_projectless = _bridge_row(
        UUID_LOCAL, handle="shared-ret", worktree_id=None, project=None, managed_id="shared-ret", live=None, status="retained",
    )
    stopped_other = _bridge_row(
        UUID_REMOTE, handle="shared-ret", worktree_id="shared-ret", project="other-proj",
        retained_managed_id="old-other", status="dormant", live=False,
    )
    monkeypatch.setattr(
        client,
        "_request",
        make_request([active_projectless], retained_bridges=[active_projectless, stopped_other]),
    )
    with pytest.raises(BridgeSelectionError) as retained_ambig:
        client.resolve_projectless_managed_bridge("shared-ret")
    assert (retained_ambig.value.status, retained_ambig.value.reason) == (409, "ambiguous_bridge_selector")

    # Older v2 provider (pre-request 426 on retained pass) falls back to confirmed v2 result.
    monkeypatch.setattr(
        client,
        "_request",
        make_request([active_projectless], inventory_version=2),
    )
    v2_match = client.resolve_projectless_managed_bridge("shared-ret")
    assert v2_match is not None and v2_match["bridge"]["managed_session_id"] == "shared-ret"

    # Expired managed source evidence or explicitly dead live=False owner -> returns None.
    monkeypatch.setattr(
        client,
        "_request",
        make_request(
            [active_projectless],
            managed_source=_stale_snap(),
            source_freshness_version=1,
        ),
    )
    assert client.resolve_projectless_managed_bridge("shared-ret") is None

    dead_projectless = _bridge_row(
        UUID_LOCAL, handle="dead-id", worktree_id=None, project=None, managed_id="dead-id", live=False, status="dormant",
    )
    monkeypatch.setattr(client, "_request", make_request([dead_projectless]))
    assert client.resolve_projectless_managed_bridge("dead-id") is None

    # Workspace handle or alias (not managed_session_id) -> returns None (no fallback).
    monkeypatch.setattr(
        client,
        "_request",
        make_request([
            _bridge_row(UUID_LOCAL, handle="ws-only", worktree_id="ws-only", project=None, managed_id="other-mgd"),
        ]),
    )
    assert client.resolve_projectless_managed_bridge("ws-only") is None


@pytest.mark.asyncio
async def test_explicit_healthy_host_send_and_read_ignore_degraded_optional_namespace_and_other_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import potential_target_inventory

    def fail_if_namespace_consulted(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("selected --host path must never consult optional namespace providers")

    monkeypatch.setattr(potential_target_inventory, "_namespaces", fail_if_namespace_consulted)

    async def remote_inventory(host: str) -> dict[str, Any]:
        if host != "healthy-peer":
            raise AssertionError(f"unselected host {host!r} must not be contacted")
        return {
            "version": 1,
            "identity_version": 3,
            "activity_version": 1,
            "activity_complete": True,
            "complete": True,
            "complete_strict": True,
            "source_freshness_version": 1,
            "freshness_sample_offset_s": 0.0,
            "sources": _local_sources(),
            "bridges": [
                _bridge_row(
                    UUID_REMOTE,
                    handle="peer-wt",
                    worktree_id="peer-wt",
                    project="demo",
                    machine="healthy-peer",
                    registered_id=UUID_REMOTE,
                    host="healthy-peer",
                )
            ],
        }

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(
                    _local_machine=SimpleNamespace(key="host-a", ssh_environments=()),
                    namespace_resolvers={"container": object()},
                ),
                remote_operations=SimpleNamespace(bridge_inventory=remote_inventory),
            )
        )
    )
    report = await bridge_fleet_inventory.fleet_inventory(request, ["healthy-peer"], project="demo")
    assert report["complete"] is True
    selected = bridge_inventory.select_bridge(report, "peer-wt")
    assert selected["bridge"]["session_id"] == UUID_REMOTE
    assert selected["bridge"]["route"]["host"] == "healthy-peer"


@pytest.mark.asyncio
async def test_uuid_resolution_refreshes_local_owner_after_15s_remote_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time as time_mod

    clock = [100.0]

    def fake_monotonic() -> float:
        return clock[0]

    monkeypatch.setattr(time_mod, "monotonic", fake_monotonic)

    local_env = SimpleNamespace(name="linux", alias="host-a")
    remote_env = SimpleNamespace(name="linux", alias="host-b")
    resolver = SimpleNamespace(
        _local_machine=SimpleNamespace(key="host-a", ssh_environments=(local_env,)),
        _local_platform="linux",
        machines={
            "host-a": SimpleNamespace(key="host-a", ssh_environments=(local_env,), ssh_ready=True),
            "host-b": SimpleNamespace(key="host-b", ssh_environments=(remote_env,), ssh_ready=True),
        },
        topology_errors=(),
        namespace_resolvers={},
    )
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(resolver=resolver)))

    async def delayed_timeout(_req: Any, hosts: list[str], **_kw: Any) -> dict[str, dict[str, Any]]:
        assert hosts == ["host-b"]
        # Advance clock by 16s so the initial 15s extension observation expires during wait.
        clock[0] += 16.0
        return {
            "host-b": {
                "availability": "unavailable",
                "reason": "remote_operation_timeout",
                "complete": False,
            }
        }

    monkeypatch.setattr(bridge_fleet_inventory, "_observe_hosts", delayed_timeout)

    def _ext_snap() -> dict[str, Any]:
        return {
            "availability": "available",
            "state": "within_budget",
            "health": "healthy",
            "age_seconds": 1.0,
            "budget_s": 15.0,
        }

    local_calls = 0
    still_live = True

    async def local_inv(_req: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal local_calls
        local_calls += 1
        row_live = True if (local_calls == 1 or still_live) else False
        return {
            "version": 1,
            "identity_version": 3,
            "host": "host-a",
            "complete": True,
            "complete_strict": True,
            "source_freshness_version": 1,
            "freshness_sample_offset_s": 0.0,
            "sources": {**_local_sources(), "extension": _ext_snap()},
            "bridges": [_bridge_row(UUID_LOCAL, registered_id=UUID_LOCAL, live=row_live)],
        }

    monkeypatch.setattr(bridge_inventory, "inventory", local_inv)

    # 1. Owner is still running after the 16s remote timeout -> fresh local re-read resolves cleanly.
    resolved = await resolve_uuid_inventory(req, UUID_LOCAL)
    assert local_calls == 2
    assert resolved["local"] is True
    assert resolved["bridge"]["session_id"] == UUID_LOCAL
    assert resolved["complete"] is False
    assert resolved["complete_strict"] is False

    # 2. If the owner died during the 16s remote timeout, fresh re-read fails closed with 503.
    local_calls = 0
    still_live = False
    with pytest.raises(BridgeSelectionError) as died:
        await resolve_uuid_inventory(req, UUID_LOCAL)
    assert local_calls == 2
    assert (died.value.status, died.value.reason) == (503, "bridge_inventory_incomplete")

    # 3. When all remote peers are healthy and the second local read restores full local
    #    completeness, recompute complete_strict=True so both passive and active local matches
    #    report complete=True, complete_strict=True (and fail closed if remote expires meanwhile).
    async def healthy_slow_remote(_req: Any, hosts: list[str], **_kw: Any) -> dict[str, dict[str, Any]]:
        assert hosts == ["host-b"]
        clock[0] += 16.0
        return {
            "host-b": {
                "version": 1,
                "identity_version": 3,
                "availability": "available",
                "complete": True,
                "complete_strict": True,
                "identity_complete": True,
                "retained_complete": True,
                "source_freshness_version": 1,
                "freshness_sample_offset_s": 0.0,
                "sources": _local_sources(),
                "bridges": [],
            }
        }

    monkeypatch.setattr(bridge_fleet_inventory, "_observe_hosts", healthy_slow_remote)
    for row_kind in (
        _bridge_row(UUID_LOCAL, status="retained", live=None, sources=["worktrees"]),
        _bridge_row(UUID_LOCAL, registered_id=UUID_LOCAL, live=True),
    ):
        local_calls = 0

        async def restoring_local(
            _req: Any, _row: dict[str, Any] = row_kind, **_kw: Any,
        ) -> dict[str, Any]:
            nonlocal local_calls
            local_calls += 1
            return {
                "version": 1,
                "identity_version": 3,
                "host": "host-a",
                "complete": True,
                "complete_strict": True,
                "source_freshness_version": 1,
                "freshness_sample_offset_s": 0.0,
                "sources": {**_local_sources(), "extension": _ext_snap()},
                "bridges": [_row],
            }

        monkeypatch.setattr(bridge_inventory, "inventory", restoring_local)
        restored = await resolve_uuid_inventory(req, UUID_LOCAL)
        assert local_calls == 2
        assert restored["local"] is True
        assert restored["complete"] is True
        assert restored["complete_strict"] is True
