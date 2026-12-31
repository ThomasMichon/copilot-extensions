"""Passive API and real CLI/client consumers do not admit or discover a target."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from agent_bridge import __main__ as cli
from agent_bridge import agent_registry
from agent_bridge import potential_target_inventory as api
from agent_bridge.agent_registry import AgentConfig, AgentResolver
from agent_bridge.agent_registry_cache import AgentRosterCache, _NamespaceEntry, _NamespaceState
from agent_bridge.client import BridgeClient, BridgeClientError
from agent_bridge.potential_targets import validate_report
from agent_bridge.protocol import HTTP_PROTOCOL_VERSION, HTTP_PROTOCOL_MIN_SUPPORTED
from agent_bridge.remote_acp_catalog import RemoteAcpCatalog
from agent_bridge.remote_acp_sources import RemoteContribution, RemoteContributionReport
from agent_bridge.routes.worktree_entry import WorktreeEntry
from agent_bridge.routes.worktrees import WorktreeDiscoveryCache

pytestmark = pytest.mark.contract("agent_bridge.potential_targets")


def forbidden(*_args: Any, **_kwargs: Any) -> Any:
    pytest.fail("passive placement read crossed an execution/discovery boundary")


@pytest.fixture
def placement_state(monkeypatch: pytest.MonkeyPatch) -> Any:
    config = AgentConfig(name="profile", project="sample", supports_worktrees=True)
    provider = SimpleNamespace(list=forbidden, resolve=forbidden, ensure_ready=forbidden)
    catalog = RemoteAcpCatalog({}, check_auth=forbidden, project_bindings=forbidden)
    target: Any = object()
    catalog.targets["configured"] = target
    catalog.contribution_report = RemoteContributionReport(
        targets={
            "scoped": RemoteContribution("scoped", "fixture", ("project:sample",), None, "invalid"),
            "foreign": RemoteContribution("foreign", "fixture", ("project:other",), None),
        }, unavailable_owners={"fixture"},
    )
    monkeypatch.setattr(catalog, "rows", forbidden)
    monkeypatch.setattr(catalog, "discover", forbidden)
    resolver: Any = SimpleNamespace(
        agents={"profile": config}, inventory_sources={},
        namespace_resolvers={"container": provider}, remote_acp_catalog=catalog,
        machine_key_for_agent=lambda _config: "fixture",
        _local_machine=SimpleNamespace(key="fixture"),
        list_agents=forbidden, list_agents_async=forbidden, resolve_async=forbidden,
    )
    workspaces = WorktreeDiscoveryCache()
    workspaces._resolver = resolver
    workspaces._sync_sources(resolver)
    workspaces._cache = {"profile": [
        WorktreeEntry(
            id="retained", agent_name="profile", machine="fixture", path="/work/retained",
            branch="topic", status="active", last_session_id="original", session_count=1,
        ),
        WorktreeEntry(
            id="unknown", agent_name="profile", machine="fixture", path="/work/unknown",
            branch="topic", status="active",
        ),
    ]}
    monkeypatch.setattr(workspaces, "render_snapshot", forbidden)
    monkeypatch.setattr(workspaces, "_sync_sources", forbidden)
    monkeypatch.setattr(workspaces, "_ensure_warm", forbidden)
    monkeypatch.setattr(workspaces, "crawl_if_empty", forbidden)
    roster = AgentRosterCache(resolver)
    roster._entries["container"] = _NamespaceEntry(
        provider, _NamespaceState.OK,
        [{"name": "container:venue", "supports_worktrees": False, "state": "stopped",
          "env": {"private": "do-not-project"}, "copilot_args": ["private"]}],
        time.monotonic() - 3600,
    )
    monkeypatch.setattr(roster, "get_snapshot", forbidden)
    session = SimpleNamespace(
        session_id="managed", acp_session_id="original", agent_name="profile",
        target=SimpleNamespace(
            type="local", host=None, worktree_id="retained",
            project="sample", cwd="/work/retained",
        ),
        status=SimpleNamespace(value="stopped"),
    )
    manager = SimpleNamespace(
        list_sessions=lambda: [session], start_session=forbidden, resume_session=forbidden,
        _session_info=forbidden, db=SimpleNamespace(list_live_sessions=forbidden),
    )
    return SimpleNamespace(
        resolver=resolver, worktree_discovery_cache=workspaces,
        agent_roster_cache=roster, session_manager=manager, topology_ready=True,
    )


@pytest.mark.asyncio
async def test_real_http_read_retains_assignment_and_incomplete_sources_without_effects(
    placement_state: Any,
) -> None:
    app = FastAPI()
    for key, value in vars(placement_state).items():
        setattr(app.state, key, value)
    app.include_router(api.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture",
    ) as client:
        response = await client.get("/api/v1/potential-targets", params={"project": "sample"})
        assert response.status_code == 200
        report = validate_report(response.json())
        rows = {row["handle"]: row for row in report["targets"]}
        assert set(rows) == {
            "profile", "retained", "unknown", "container:venue",
            "remote-acp:scoped", "remote-acp:configured",
        }
        assert rows["retained"]["assignment"] == {
            "status": "assigned", "native_session_ids": ["original"],
            "managed_session_ids": ["managed"],
        }
        assert rows["retained"]["allocation"]["behavior"] == "explicit-resume"
        assert rows["unknown"]["assignment"]["status"] == "unknown"
        assert rows["container:venue"]["observation"]["freshness"] == "stale"
        assert rows["remote-acp:scoped"]["declared_state"] == "unavailable"
        assert report["complete"] is False
        assert "private" not in repr(report)
        assert (await client.get("/api/v1/potential-targets")).status_code == 422
        filtered = (await client.get("/api/v1/potential-targets", params={
            "project": "sample", "namespace": "container",
        })).json()
        assert [row["handle"] for row in filtered["targets"]] == ["container:venue"]
    assert placement_state.agent_roster_cache._entries["container"].generation == 0
    assert placement_state.worktree_discovery_cache._refresh.generation == 0


@pytest.mark.parametrize("change", ["resolver", "worktree-source", "provider", "missing"])
def test_stale_owner_bindings_are_not_reused_as_current_placements(
    placement_state: Any, change: str,
) -> None:
    state = placement_state
    if change == "resolver":
        state.resolver = SimpleNamespace(**vars(state.resolver))
    elif change == "worktree-source":
        state.resolver.agents["profile"].cwd = "/replacement"
    elif change == "provider":
        state.resolver.namespace_resolvers["container"] = object()
    else:
        state.worktree_discovery_cache = None
        state.agent_roster_cache = None
    report = api.inventory(state, project="sample")
    handles = {row["handle"] for row in report["targets"]}
    if change in {"resolver", "worktree-source", "missing"}:
        assert "retained" not in handles
        assert report["sources"]["worktrees"]["complete"] is False
    if change in {"resolver", "provider", "missing"}:
        assert "container:venue" not in handles
        assert report["sources"]["namespaces"]["complete"] is False


def test_loaded_project_binding_never_broadens_a_remote_declarations_scope(
    placement_state: Any,
) -> None:
    catalog = placement_state.resolver.remote_acp_catalog
    catalog.contribution_report.targets["bound"] = RemoteContribution(
        "bound", "fixture", ("global",), None,
    )
    catalog.bindings["bound"] = SimpleNamespace(plugin="fixture", project="other")
    current = api.inventory(placement_state, project="sample")
    assert "remote-acp:bound" not in {row["handle"] for row in current["targets"]}
    selected = api.inventory(placement_state, project="other")
    bound = next(row for row in selected["targets"] if row["handle"] == "remote-acp:bound")
    assert bound["projects"] == ["other"] and bound["global_scope"] is False


def test_out_of_scope_binding_cannot_move_a_declared_remote_target(
    placement_state: Any,
) -> None:
    catalog = placement_state.resolver.remote_acp_catalog
    catalog.bindings["scoped"] = SimpleNamespace(plugin="fixture", project="other")
    current = api.inventory(placement_state, project="sample")
    scoped = next(row for row in current["targets"] if row["handle"] == "remote-acp:scoped")
    assert scoped["projects"] == ["sample"] and scoped["global_scope"] is False
    foreign = api.inventory(placement_state, project="other")
    assert "remote-acp:scoped" not in {row["handle"] for row in foreign["targets"]}


def test_global_profile_retains_a_matching_stopped_assignment(
    placement_state: Any,
) -> None:
    placement_state.resolver.agents["profile"].project = None
    placement_state.resolver.agents["profile"].cwd = "/work/retained"
    placement_state.session_manager.list_sessions()[0].target.project = None
    report = api.inventory(placement_state, all_projects=True)
    profile = next(row for row in report["targets"] if row["handle"] == "profile")
    assert profile["assignment"] == {
        "status": "assigned", "native_session_ids": ["original"],
        "managed_session_ids": ["managed"],
    }


def test_repository_inventory_failure_qualifies_surviving_fresh_workspace_sources(
    placement_state: Any,
) -> None:
    cache = placement_state.worktree_discovery_cache
    cache._refresh.initialized = True
    cache._refresh.sources["profile"].updated = time.monotonic()
    before = api.inventory(placement_state, project="sample")
    assert before["sources"]["worktrees"]["complete"] is True
    placement_state.resolver.repository_inventory_unavailable = True
    after = api.inventory(placement_state, project="sample")
    assert after["sources"]["worktrees"]["complete"] is False
    assert after["sources"]["worktrees"]["repository_inventory"]["availability"] == "unavailable"
    assert after["sources"]["configured"]["complete"] is False
    assert "retained" in {row["handle"] for row in after["targets"]}


def test_configured_source_retains_load_failure_without_exposing_error_content(
    placement_state: Any,
) -> None:
    placement_state.resolver.topology_errors = ["load-failed: do-not-project"]
    report = api.inventory(placement_state, project="sample")
    assert report["sources"]["configured"] == {
        "complete": False, "freshness": "configured", "error_count": 1,
    }
    assert "profile" in {row["handle"] for row in report["targets"]}
    assert "do-not-project" not in repr(report)


@pytest.mark.asyncio
async def test_passive_startup_read_does_not_claim_topology_loaded_before_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = AgentResolver(
        {}, {}, resolved_local_identity=(None, agent_registry._detect_platform()),
    )
    monkeypatch.setattr(resolver, "list_agents", forbidden)
    monkeypatch.setattr(resolver, "refresh_provider_resolvers", forbidden)
    app = FastAPI()
    app.state.resolver = resolver
    app.state.topology_ready = False
    app.state.session_manager = SimpleNamespace(list_sessions=lambda: [])
    app.include_router(api.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture",
    ) as client:
        before = (await client.get("/api/v1/potential-targets", params={
            "all_projects": "true",
        })).json()
        assert before["targets"] == []
        assert before["sources"]["configured"] == {
            "complete": False, "freshness": "unknown", "error_count": 0,
            "reason": "topology-not-ready",
        }
        app.state.topology_ready = True
        after = (await client.get("/api/v1/potential-targets", params={
            "all_projects": "true",
        })).json()
        assert after["sources"]["configured"] == {
            "complete": True, "freshness": "configured", "error_count": 0,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["project", "host", "cwd"])
async def test_worktree_capture_rejects_configuration_changed_since_scan(change: str) -> None:
    from zdd.private_protocol import PrivateIPCError

    from agent_bridge.loop_governance import LoopGovernance
    from agent_bridge.worktree_runtime import capture_worktrees

    resolver = AgentResolver(
        {"profile": AgentConfig(name="profile", project="sample", cwd="/work/base")}, {},
        resolved_local_identity=(None, agent_registry._detect_platform()),
    )
    governance = LoopGovernance(helper=lambda _point: {"status": "ready"})
    cache = WorktreeDiscoveryCache()
    cache.start(resolver, governance=governance)
    cache._cache = {"profile": [WorktreeEntry(
        id="retained", agent_name="profile", machine="fixture", path="/work/retained",
        branch="topic", status="active", last_session_id="original", session_count=1,
    )]}
    setattr(resolver.agents["profile"], change, "replacement")
    with pytest.raises(PrivateIPCError):
        capture_worktrees(cache, resolver, governance)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["live", "pre-capture", "restored"])
@pytest.mark.parametrize("change", ["alias", "environment", "user", "port", "shell"])
@pytest.mark.parametrize("source", ["configured", "inventory"])
async def test_workspace_cache_rejects_topology_only_transport_changes(
    monkeypatch: pytest.MonkeyPatch, phase: str, change: str, source: str,
) -> None:
    from zdd.private_protocol import PrivateIPCError

    from agent_bridge.loop_governance import LoopGovernance
    from agent_bridge.topology import MachineConfig, SshEnvironment
    from agent_bridge.worktree_runtime import capture_worktrees, restore_worktrees

    machine = MachineConfig(
        key="remote", display_name="Remote", ssh_ready=True,
        ssh_environments=[SshEnvironment(name="linux", alias="remote-original")],
    )
    config = AgentConfig(name="profile", project="sample", host="remote", cwd="/work/base")
    resolver = AgentResolver(
        {"profile": config} if source == "configured" else {},
        {"remote": machine}, resolved_local_identity=(None, agent_registry._detect_platform()),
        inventory_sources={"profile": config} if source == "inventory" else {},
    )
    governance = LoopGovernance(helper=lambda _point: {"status": "ready"})
    cache = WorktreeDiscoveryCache()
    cache.start(resolver, governance=governance)
    cache._cache = {"profile": [WorktreeEntry(
        id="retained", agent_name="profile", machine="remote", path="/work/retained",
        branch="topic", status="active", last_session_id="original", session_count=1,
    )]}
    selected = (
        restore_worktrees(capture_worktrees(cache, resolver, governance), resolver)
        if phase == "restored" else cache
    )
    monkeypatch.setattr(resolver, "resolve", forbidden)
    monkeypatch.setattr(resolver, "refresh_provider_resolvers", forbidden)
    monkeypatch.setattr(selected, "render_snapshot", forbidden)
    if change == "alias":
        machine.ssh_environments[0].alias = "remote-replacement"
    elif change == "environment":
        machine.ssh_environments.append(SshEnvironment(name="wsl", alias="remote-replacement"))
    else:
        setattr(machine.ssh_environments[0], change, {
            "user": "replacement-user", "port": 2222, "shell": "zsh",
        }[change])
    if phase == "pre-capture":
        with pytest.raises(PrivateIPCError):
            capture_worktrees(cache, resolver, governance)
        return
    session = SimpleNamespace(
        session_id="replacement", acp_session_id="replacement-native", agent_name="profile",
        target=SimpleNamespace(
            type="ssh", host="remote-replacement", worktree_id="retained",
            project="sample", cwd="/work/retained", execution_space_key="remote",
        ), status=SimpleNamespace(value="stopped"),
    )
    report = api.inventory(SimpleNamespace(
        resolver=resolver, topology_ready=True, worktree_discovery_cache=selected,
        session_manager=SimpleNamespace(list_sessions=lambda: [session]),
    ), project="sample")
    assert "retained" not in {row["handle"] for row in report["targets"]}
    assert report["sources"]["worktrees"]["complete"] is False
    assert cache._refresh.generation == 0


@pytest.mark.parametrize("expired", [False, True])
def test_workspace_freshness_uses_owner_window_and_original_source_deadline(
    placement_state: Any, expired: bool,
) -> None:
    cache = placement_state.worktree_discovery_cache
    cache._interval = 120.0
    cache._refresh.initialized = True
    source = cache._refresh.sources["profile"]
    source.updated = time.monotonic() - 60.0
    source.valid_until = time.monotonic() - 1.0 if expired else None
    report = api.inventory(placement_state, project="sample")
    evidence = report["sources"]["worktrees"]
    assert evidence["complete"] is not expired
    assert evidence["sources"]["profile"]["freshness"] == ("stale" if expired else "fresh")


@pytest.mark.parametrize("kind", ["worktree", "profile"])
@pytest.mark.parametrize("retained_machine", [None, "fixture", "foreign"])
def test_assignment_adapter_preserves_retained_execution_space(
    placement_state: Any, kind: str, retained_machine: str | None,
) -> None:
    session = placement_state.session_manager.list_sessions()[0]
    session.target.execution_space_key = retained_machine
    session.acp_session_id = "managed-native"
    if kind == "profile":
        placement_state.resolver.agents["profile"].cwd = "/work/retained"
        placement_state.resolver.machine_key_for_agent = lambda _config: None
    report = api.inventory(placement_state, project="sample")
    row = next(
        row for row in report["targets"]
        if row["handle"] == ("retained" if kind == "worktree" else "profile")
    )
    expected = retained_machine != "foreign"
    assert row["assignment"]["managed_session_ids"] == (["managed"] if expected else [])
    assert ("managed-native" in row["assignment"]["native_session_ids"]) is expected
    if kind == "worktree":
        assert "original" in row["assignment"]["native_session_ids"]


@pytest.mark.asyncio
@pytest.mark.parametrize("frozen,change", [
    ("roster", None), ("worktrees", None), ("both", None),
    ("both", "project"), ("both", "host"), ("both", "cwd"), ("both", "provider"),
])
async def test_restored_owner_caches_retain_placements_without_active_reads(
    monkeypatch: pytest.MonkeyPatch, frozen: str, change: str | None,
) -> None:
    from agent_bridge.loop_governance import LoopGovernance
    from agent_bridge.roster_runtime import capture_roster, restore_roster
    from agent_bridge.worktree_runtime import capture_worktrees, restore_worktrees

    resolver = AgentResolver(
        {"profile": AgentConfig(name="profile", project="sample", cwd="/work/base")}, {},
        resolved_local_identity=(None, agent_registry._detect_platform()),
    )
    provider: Any = SimpleNamespace(
        prefix="container", list=forbidden, resolve=forbidden, ensure_ready=forbidden,
    )
    resolver.register_namespace_resolver(provider)
    roster = AgentRosterCache(resolver)
    now = time.monotonic()
    roster._discovery_ever_ok = True
    roster._discovery_ok_at = now
    roster._entries["container"] = _NamespaceEntry(
        provider, _NamespaceState.OK, [{"name": "container:restored"}], now,
    )
    governance = LoopGovernance(helper=lambda _point: {"status": "ready"})
    workspaces = WorktreeDiscoveryCache()
    workspaces.start(resolver, governance=governance)
    workspaces._cache = {"profile": [WorktreeEntry(
        id="restored", agent_name="profile", machine="fixture", path="/work/restored",
        branch="topic", status="active", last_session_id="native-retained", session_count=1,
    )]}
    selected_roster: Any = (
        restore_roster(capture_roster(roster, resolver), resolver)
        if frozen in {"roster", "both"} else roster
    )
    selected_workspaces = (
        restore_worktrees(capture_worktrees(workspaces, resolver, governance), resolver)
        if frozen in {"worktrees", "both"} else workspaces
    )
    monkeypatch.setattr(resolver, "list_agents", forbidden)
    monkeypatch.setattr(resolver, "refresh_provider_resolvers", forbidden)
    monkeypatch.setattr(type(selected_roster), "get_snapshot", forbidden)
    monkeypatch.setattr(type(selected_workspaces), "render_snapshot", forbidden)
    if change == "provider":
        resolver.unregister_namespace_resolver("container")
        replacement: Any = SimpleNamespace(
            prefix="container", list=forbidden, resolve=forbidden, ensure_ready=forbidden,
        )
        resolver.register_namespace_resolver(replacement)
    elif change is not None:
        setattr(resolver.agents["profile"], change, "replacement")
    app = FastAPI()
    app.state.resolver = resolver
    app.state.agent_roster_cache = selected_roster
    app.state.worktree_discovery_cache = selected_workspaces
    app.state.session_manager = SimpleNamespace(list_sessions=lambda: [])
    app.include_router(api.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://fixture",
    ) as client:
        response = await client.get("/api/v1/potential-targets", params={"all_projects": "true"})
    assert response.status_code == 200
    report = validate_report(response.json())
    rows = {row["handle"]: row for row in report["targets"]}
    if change in {"project", "host", "cwd"}:
        assert "restored" not in rows
        assert report["sources"]["worktrees"]["complete"] is False
        assert report["sources"]["worktrees"]["reason"] == "cache-invalid"
    else:
        assert rows["restored"]["assignment"]["native_session_ids"] == ["native-retained"]
    if change == "provider":
        assert "container:restored" not in rows
        assert report["sources"]["namespaces"]["complete"] is False
        assert report["sources"]["namespaces"]["reason"] == "cache-invalid"
    else:
        assert "container:restored" in rows
    assert workspaces._refresh.generation == 0
    assert roster._entries["container"].generation == 0


@pytest.mark.parametrize("ready", [False, True])
@pytest.mark.parametrize("retained_user", [None, "selected-user", "other-user"])
def test_global_ssh_profile_uses_launch_environment_for_stopped_assignment(
    monkeypatch: pytest.MonkeyPatch, ready: bool, retained_user: str | None,
) -> None:
    from agent_bridge.topology import MachineConfig, SshEnvironment

    machine = MachineConfig(
        key="remote", display_name="Remote", ssh_ready=ready,
        ssh_environments=[
            SshEnvironment(name="windows", alias="remote-windows", shell="pwsh"),
            SshEnvironment(name="posix", alias="remote-posix", shell="bash", user="selected-user"),
        ],
    )
    config = AgentConfig(
        name="profile", host="remote", cwd="/work/retained", ssh_user="fallback-user",
    )
    resolver = AgentResolver(
        {"profile": config}, {"remote": machine},
        resolved_local_identity=(None, agent_registry._detect_platform()),
    )
    monkeypatch.setattr(resolver, "list_agents", forbidden)
    monkeypatch.setattr(resolver, "resolve", forbidden)
    monkeypatch.setattr(resolver, "resolve_async", forbidden)
    target = SimpleNamespace(
        type="ssh", host="remote-posix", cwd=config.cwd, worktree_id=None, project=None,
        user=retained_user,
    )
    session = SimpleNamespace(
        session_id="managed", acp_session_id="original", agent_name="profile",
        target=target, status=SimpleNamespace(value="stopped"),
    )
    state = SimpleNamespace(
        resolver=resolver, session_manager=SimpleNamespace(list_sessions=lambda: [session]),
    )
    report = api.inventory(state, all_projects=True)
    profile = next(row for row in report["targets"] if row["handle"] == "profile")
    matches = retained_user == "selected-user"
    assert profile["assignment"] == {
        "status": "assigned" if matches else "unknown",
        "native_session_ids": ["original"] if matches else [],
        "managed_session_ids": ["managed"] if matches else [],
    }
    assert all(value not in repr(report) for value in ("selected-user", "fallback-user", "other-user"))


@pytest.mark.parametrize("argv", [
    ["--project", "sample", "--json", "potential-targets"],
    ["--project", "sample", "potential-targets", "--json"],
    ["potential-targets", "--all-projects", "--namespace", "container", "--json"],
])
def test_actual_parser_uses_passive_client_with_explicit_scope(
    placement_state: Any, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], argv: list[str],
) -> None:
    calls = []
    client = BridgeClient("http://fixture", "fixture", connect_grace=0)

    def request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        calls.append((method, path))
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED,
                "capabilities": {"potential_targets": 1},
            }
        assert method == "GET" and path == "/api/v1/potential-targets"
        scope = dict(kwargs["params"])
        if "all_projects" in scope:
            scope["all_projects"] = scope["all_projects"] == "true"
        return api.inventory(placement_state, **scope)

    def get_client(**kwargs: Any) -> BridgeClient:
        assert kwargs == {"ensure": False}
        return client

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(cli, "_get_client", get_client)
    cli.main(argv)
    report = validate_report(json.loads(capsys.readouterr().out))
    assert calls == [("GET", "/health"), ("GET", "/api/v1/potential-targets")]
    assert len(report["targets"]) == (1 if "--all-projects" in argv else 6)


@pytest.mark.parametrize("capability", [None, 0, True])
def test_prior_provider_refuses_before_request_without_legacy_fallback(
    capability: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = BridgeClient("http://fixture", "fixture", connect_grace=0)
    calls = []

    def request(method: str, path: str, **_kwargs: Any) -> dict[str, Any]:
        calls.append(path)
        assert method == "GET" and path == "/health"
        return {
            "protocol_version": HTTP_PROTOCOL_VERSION,
            "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED,
            "capabilities": {"potential_targets": capability},
        }

    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(BridgeClientError) as refused:
        client.list_potential_targets(project="sample")
    assert refused.value.status == 426
    assert calls == ["/health"]


def test_unscoped_targets_refuses_before_contact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_sender_repo", lambda: None)
    monkeypatch.setattr(cli, "_get_client", forbidden)
    with pytest.raises(SystemExit, match="project"):
        cli.main(["potential-targets"])


def test_existing_mixed_targets_keeps_its_refresh_and_json_contract(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls = []
    legacy = {"version": 1, "targets": [
        {"kind": "managed", "handle": "managed", "session": {"session_id": "managed"}},
        {"kind": "worktree", "handle": "workspace", "worktree": {"id": "workspace"}},
    ], "sources": {}}

    def get_client(**kwargs: Any) -> Any:
        assert kwargs == {"ensure": False}

        def listing(**scope: Any) -> dict[str, Any]:
            calls.append(scope)
            return legacy

        return SimpleNamespace(list_targets=listing, list_potential_targets=forbidden)

    monkeypatch.setattr(cli, "_get_client", get_client)
    cli.main(["targets", "--refresh", "--json"])
    assert json.loads(capsys.readouterr().out) == legacy
    assert calls == [{"refresh": True}]


def test_cwd_scope_human_output_and_strict_syntax_remain_passive(
    placement_state: Any, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def listing(**scope: Any) -> dict[str, Any]:
        assert scope["project"] == "sample" and scope["all_projects"] is False
        return api.inventory(placement_state, **scope)

    monkeypatch.setattr(cli, "_sender_repo", lambda: "sample")
    monkeypatch.setattr(cli, "_get_client", lambda **_kwargs: SimpleNamespace(
        list_potential_targets=listing,
    ))
    cli.main(["potential-targets"])
    output = capsys.readouterr()
    assert "assignment=unknown" in output.out
    assert "allocation=explicit-resume admission=required" in output.out
    assert "incomplete" in output.err
    monkeypatch.setattr(cli, "_get_client", forbidden)
    with pytest.raises(SystemExit) as typo:
        cli.main(["potential-targets", "--refresh"])
    assert typo.value.code == 2


def test_executing_cli_declares_optional_passive_read_without_daemon_contact(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_get_client", forbidden)
    cli.main(["version", "--contracts-json"])
    contracts = json.loads(capsys.readouterr().out)
    assert contracts["schema"] == "agent-bridge.cli-contracts"
    assert contracts["contracts"]["agent-bridge.potential-targets"] == {
        "version": 1, "capabilities": ["passive-placement-inventory"],
    }
    assert contracts["contracts"]["agent-bridge.resume"]["version"] == 1
