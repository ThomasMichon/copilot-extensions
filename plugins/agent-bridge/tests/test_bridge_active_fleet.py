"""Native activity, declared routes and the common CLI use one passive inventory."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any

import psutil
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_potential_targets import placement_state as placement_state
from test_worktree_metadata import metadata_boundary as metadata_boundary
from test_worktree_native_resume import boundary as boundary


@pytest.mark.parametrize("prior_unreadable", [False, True])
@pytest.mark.asyncio
async def test_native_observation_cannot_initially_pin_a_reused_receiver(
    monkeypatch: pytest.MonkeyPatch, prior_unreadable: bool,
) -> None:
    from agent_bridge.live_delivery_state import DeliveryStateObservation, LiveDeliveryState

    state = LiveDeliveryState()
    value = DeliveryStateObservation(pid=123, process_started_at=10.5, generation="g")
    row = {"session_id": "native", "machine": "local", **value.model_dump()}

    if prior_unreadable:
        def unavailable(pid: int) -> psutil.Process:
            raise psutil.AccessDenied(pid)

        with monkeypatch.context() as scoped:
            scoped.setattr(psutil, "Process", unavailable)
            await state.publish_local("native", value)

    monkeypatch.setattr(psutil, "Process", lambda _: SimpleNamespace(
        pid=123, exe=lambda: "copilot", create_time=lambda: 20.0,
        status=lambda: psutil.STATUS_RUNNING, is_running=lambda: True,
    ))
    await state.publish_local("native", value)
    assert not await state.observe_native_processes([row], "local")


@pytest.mark.asyncio
async def test_native_inventory_keeps_verified_rows_when_process_probe_budget_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import live_delivery_state as delivery

    clock = 0.0
    states: list[dict[str, Any]] = []
    checked: list[int] = []

    def probe(pid: int, started: float) -> delivery.NativeProcess:
        nonlocal clock
        checked.append(pid)
        clock += 0.5
        return delivery.NativeProcess(started, pid, started)

    monkeypatch.setattr(delivery, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(delivery, "local_copilot_process", probe)
    state = delivery.LiveDeliveryState()
    for sid, pid in (("receiver-1", 1), ("receiver-2", 2), ("same-receiver", 1)):
        value = delivery.DeliveryStateObservation(pid=pid, process_started_at=10.0, generation="g")
        await state.publish_local(sid, value)
        states.append({"session_id": sid, "machine": "local", **value.model_dump()})
    checked.clear()
    assert await state.observe_native_processes(states, "local") == {"receiver-1", "same-receiver"}
    assert checked == [1]


@pytest.mark.parametrize("sidecar", [False, True])
@pytest.mark.asyncio
async def test_native_observation_pins_renamed_windows_worker_through_its_receiver(
    monkeypatch: pytest.MonkeyPatch, sidecar: bool,
) -> None:
    from agent_bridge.live_delivery_state import DeliveryStateObservation, LiveDeliveryState

    monkeypatch.setattr("agent_bridge.live_delivery_state.sys", SimpleNamespace(platform="win32"))
    worker = SimpleNamespace(
        pid=61, exe=lambda: "copilot.exe.old-build", create_time=lambda: 10.0,
        is_running=lambda: True, status=lambda: psutil.STATUS_RUNNING,
    )
    receiver = SimpleNamespace(
        pid=81, exe=lambda: "node.exe", create_time=lambda: 13.0,
        parent=lambda: worker, is_running=lambda: True, status=lambda: psutil.STATUS_RUNNING,
    ) if sidecar else worker
    monkeypatch.setattr(psutil, "Process", lambda _: receiver)
    state = LiveDeliveryState()
    value = DeliveryStateObservation(
        pid=receiver.pid, process_started_at=receiver.create_time() + 0.25, generation="g",
    )
    row = {"session_id": "native", "machine": "local", **value.model_dump()}
    await state.publish_local("native", value)
    assert await state.observe_native_processes([row], "local") == {"native"}
    worker.is_running = lambda: False
    assert not await state.observe_native_processes([row], "local")


@pytest.mark.asyncio
async def test_active_fleet_preserves_observed_mux_and_explains_unconfirmed_candidate(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import bridge_fleet_inventory as fleet
    from agent_bridge.bridge_inventory import inventory
    from agent_bridge.live_delivery_state import (
        DeliveryStateObservation, LiveDeliveryState, NativeProcess,
    )
    from agent_bridge.routes.live_delivery_state import publish_state
    from test_bridge_inventory import sources, workspace

    bound = metadata_boundary
    state = bound.request.app.state
    state.resolver = SimpleNamespace(agents={}, _local_machine=SimpleNamespace(key="host-a"))
    state.live_delivery_state = LiveDeliveryState()
    state.db = bound.db
    mux = workspace(live=True)
    mux["worktree"].update(
        mux_session=True, last_session_id="native-a", session_lock_live=True,
        live_session_ids=["native-a"],
    )
    mux["observation"] = {"freshness": "stale", "completeness": "incomplete"}
    evidence = sources()
    evidence["worktrees"] = mux["observation"]
    bound.db.register_live_session(
        "native-a", machine="host-a", cwd=mux["worktree"]["path"],
        worktree_id="workspace-a", repo="demo", branch=None, pid=123, role=None,
        process_started_at=10.5, now=time.time(),
    )
    actual_start = 10.0
    monkeypatch.setattr(
        "agent_bridge.live_delivery_state.local_copilot_process",
        lambda pid, _reported: NativeProcess(actual_start, pid, actual_start) if pid == 123 else None,
    )
    include_workspace = True

    async def workspaces(
        _request: Any, *, report_sample: bool = False, transport_free: bool = False,
    ) -> dict[str, Any]:
        assert transport_free is False
        from agent_bridge.routes.worktree_entry import parse_worktree_list

        (entry,) = parse_worktree_list(json.dumps({"worktrees": [mux["worktree"]]}), "demo")
        return {
            "groups": {"demo": [entry.to_dict()]} if include_workspace else {},
            "discovery": evidence["worktrees"],
        }

    monkeypatch.setattr("agent_bridge.bridge_observations.local_worktrees", workspaces)
    monkeypatch.setattr(
        "agent_bridge.routes.worktree_refresh.worktree_sources",
        lambda _resolver: {"demo": SimpleNamespace(project="demo")},
    )
    observation = DeliveryStateObservation(pid=123, process_started_at=10.5, generation="g")
    await publish_state("native-a", observation, bound.request)

    async def roster(
        *other: tuple[str, dict[str, Any]],
    ) -> dict[str, Any]:
        local = await inventory(bound.request, local_only=True)
        return fleet._report(
            {"host-a": {**local, "identity_complete": True}, **dict(other)}, active=True,
        )

    positive = await inventory(bound.request, local_only=True)
    result = await roster()
    (row,) = result["bridges"]
    assert row["session_id"] == "native-a"
    assert (row["hosting"], row["active"], row["control"]) == ("mux", True, "registered")
    assert result["complete"] is False
    assert not result.get("unlisted_live")

    include_workspace = False
    (row,) = (await roster())["bridges"]
    assert (row["session_id"], row["worktree_id"], row["active"]) == (
        "native-a", "workspace-a", True,
    )
    include_workspace = True

    evidence["worktrees"] = {"freshness": "fresh", "completeness": "complete"}
    mux["worktree"].update(session_lock_live=False, live_session_ids=[])
    local_active = await inventory(bound.request, local_only=True, active=True)
    assert not local_active["bridges"]
    assert local_active["unlisted_live"][0]["activity_reason"] == "native_activity_conflict"
    assert (await roster())["unlisted_live"][0]["activity_reason"] == "native_activity_conflict"
    disputed = await roster(("host-a-alias", {**positive, "identity_complete": True}))
    assert not disputed["bridges"]
    assert disputed["unlisted_live"][0]["activity_reason"] == "native_activity_conflict"
    evidence["worktrees"] = mux["observation"]
    mux["worktree"].update(session_lock_live=True, live_session_ids=["native-a"])

    actual_start = 20.0  # Reused PID: the accepted native observation belongs to the old process.
    await publish_state("native-a", observation, bound.request)
    result = await roster()
    assert result["bridges"] == []
    assert result["activity_complete"] is False
    assert result["unlisted_live"] == [{
        "diagnostic": "unlisted-live", "host": "host-a", "project": "demo",
        "handle": "workspace-a", "worktree_id": "workspace-a",
        "hosting": "mux",
        "activity_reason": "native_process_unconfirmed",
    }]

    include_workspace = False
    result = await roster()
    assert not result["bridges"]
    assert result["unlisted_live"][0]["worktree_id"] == "workspace-a"


@pytest.mark.parametrize(("supported", "empty_exclusion"), [
    pytest.param(False, False, id="prior_provider"),
    pytest.param(True, False, id="current_provider"),
    pytest.param(True, True, id="empty_exclusion"),
])
def test_actual_active_fleet_cli_negotiates_and_reads_without_native_execution(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], supported: bool, empty_exclusion: bool,
) -> None:
    from agent_bridge import __main__ as cli, agent_registry
    from agent_bridge.bridge_inventory import inventory as local_inventory
    from agent_bridge.client import BridgeClient, BridgeClientError
    from agent_bridge.protocol import HTTP_PROTOCOL_MIN_SUPPORTED, HTTP_PROTOCOL_VERSION
    from agent_bridge.topology import MachineConfig, SshEnvironment
    from agent_bridge.worktree_native_resume import router

    bound = metadata_boundary
    machine = MachineConfig(
        key="fixture-machine", display_name="Fixture", ssh_ready=True,
        ssh_environments=[SshEnvironment(name="linux", alias="fixture-loopback")],
    )
    agents = agent_registry.parse_agent_registry({"example": {
        "host": machine.key, "ssh_environment": "linux",
        "project": "example-project", "cwd": bound.entry.path,
    }})
    monkeypatch.setattr(agent_registry, "_detect_local_machine", lambda *_args: (machine, "linux"))
    resolver = agent_registry.AgentResolver(agents, {machine.key: machine})
    bound.request.app.state.resolver = resolver
    bound.entry.machine = machine.key
    bound.entry.session_count = 1
    bound.entry.last_session_id = "previous-native"
    bound.entry.session_lock_live = True
    bound.entry.live_session_ids = ["native-current"]
    bound.db.register_live_session(
        "native-current", machine=None, cwd=bound.entry.path,
        worktree_id=None, repo=None, branch=None, pid=None, role=None, now=time.time(),
    )
    cache = bound.request.app.state.worktree_discovery_cache
    cache._resolver = resolver
    cache._sync_sources(resolver)
    cache._cache = {"example": [bound.entry]}
    cache._refresh.published(cache._refresh.epoch, {"example": None})

    app = FastAPI()
    app.state = bound.request.app.state
    app.include_router(router)
    calls: list[tuple[str, dict[str, Any] | None]] = []

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "protocol_version": HTTP_PROTOCOL_VERSION,
            "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED,
            "capabilities": {
                "bridge_inventory": 3,
                **({"bridge_activity": 1, "bridge_fleet": 1} if supported else {}),
            },
        }

    bridge = BridgeClient("http://testserver", "fixture-token")
    local_reads = []

    async def counted_inventory(request: Any, **kwargs: Any) -> dict[str, Any]:
        local_reads.append(kwargs)
        return await local_inventory(request, **kwargs)

    monkeypatch.setattr("agent_bridge.bridge_fleet_inventory.inventory", counted_inventory)
    with TestClient(app) as http:
        def request(method: str, path: str, **kwargs: Any) -> Any:
            calls.append((path, kwargs.get("params")))
            response = http.request(method, path, params=kwargs.get("params"))
            if response.is_error:
                raise BridgeClientError(response.status_code, response.json()["detail"])
            return response.json()

        monkeypatch.setattr(bridge, "_request", request)
        monkeypatch.setattr(cli, "_sender_repo", lambda: "must-not-limit-the-fleet")
        monkeypatch.setattr(
            cli, "_get_client",
            lambda **kwargs: bridge if kwargs.get("ensure") is False
            else pytest.fail("listing unexpectedly ensured daemon"),
        )
        argv = ["list", "--active", "--fleet", "--json"]
        if empty_exclusion:
            argv += ["--exclude-host", ""]
            with pytest.raises(SystemExit) as refused:
                cli.main(argv)
            assert refused.value.code == 1
            assert local_reads == []
            assert calls == [
                ("/health", None),
                ("/api/v1/bridges", {
                    "active": "true", "fleet": "true", "excluded_hosts": "", "coverage": "true",
                }),
            ]
            assert not capsys.readouterr().out
        elif supported:
            cli.main(argv)
            result = json.loads(capsys.readouterr().out)
            (row,) = result["bridges"]
            assert row["session_id"] == "native-current"
            assert row["active"] is True
            assert row["registered_session_id"] == "native-current"
            assert result["activity_complete"] is True
            assert row["route"]["host"] == machine.key
            assert row["project"] == "example-project"
            assert calls == [
                ("/health", None),
                ("/api/v1/bridges", {"active": "true", "fleet": "true", "coverage": "true"}),
            ]
        else:
            with pytest.raises(SystemExit) as refused:
                cli.main(argv)
            assert refused.value.code == 1
            assert calls == [("/health", None)]
            assert not capsys.readouterr().out
    bound.manager.start_session.assert_not_called()
    bound.manager.resume_session.assert_not_called()
    assert not bound.calls


def test_explicit_project_remains_scoped_with_active_fleet(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_bridge import __main__ as cli

    calls = []

    def listing(**scope: Any) -> dict[str, Any]:
        calls.append(scope)
        return {"version": 1, "bridges": [], "sources": {}, "complete": False}

    monkeypatch.setattr(cli, "_get_client", lambda **_kwargs: SimpleNamespace(list_bridges=listing))
    cli.main(["--project", "example", "list", "--active", "--fleet", "--json"])
    assert calls[0]["project"] == "example"
    assert calls[0]["all_projects"] is False
    assert calls[0]["active"] is True
    assert calls[0]["fleet"] is True
    capsys.readouterr()


def test_legacy_listing_warns_without_changing_registered_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_bridge import __main__ as cli

    original = [{"session_id": "native-original", "status": "live"}]
    monkeypatch.setattr(
        cli, "_get_client",
        lambda **_kwargs: SimpleNamespace(list_live_sessions=lambda **_kw: original),
    )
    cli.main(["live-sessions", "list", "--json"])
    output = capsys.readouterr()
    assert json.loads(output.out) == original
    assert "DEPRECATED" in output.err
    assert "list --active --fleet" in output.err


@pytest.mark.asyncio
@pytest.mark.parametrize("excluded", ["excluded", "excluded-profile"])
async def test_declared_fleet_does_not_probe_exclusions_or_invent_venue_ssh(
    monkeypatch: pytest.MonkeyPatch, excluded: str,
) -> None:
    from agent_bridge import bridge_fleet_inventory as fleet
    from agent_bridge.topology import MachineConfig, SshEnvironment

    machines = {
        "available": MachineConfig(
            key="available", display_name="Available", ssh_ready=True,
            ssh_environments=[SshEnvironment(name="linux", alias="declared-profile")],
        ),
        "excluded": MachineConfig(
            key="excluded", display_name="Excluded", ssh_ready=True,
            ssh_environments=[SshEnvironment(name="linux", alias="excluded-profile")],
        ),
        "venue": MachineConfig(key="venue", display_name="Provider venue"),
    }
    calls = []

    async def remote(host: str) -> dict[str, Any]:
        calls.append(host)
        return {
            "version": 1, "identity_version": 2, "activity_version": 1,
            "activity_complete": True, "bridges": [], "sources": {}, "complete": True,
        }

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        resolver=SimpleNamespace(machines=machines, _local_machine=None, namespace_resolvers={}),
        remote_operations=SimpleNamespace(bridge_inventory=remote),
    )))
    result = await fleet.declared_fleet_inventory(request, [excluded], active=True)
    assert calls == ["available"]
    assert result["sources"]["hosts"]["excluded"]["reason"] == "excluded"
    assert result["sources"]["hosts"]["venue"]["reason"] == "declared_route_unavailable"
    assert result["complete"] is False
    assert result["bridges"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "excluded", "ssh_ready"), [
    ("windows", None, True),
    ("wsl", None, True),
    ("windows", "fixture-wsl", True),
    ("windows", "fixture-win", True),
    ("windows", "fixture-machine", True),
    ("windows", None, False),
])
async def test_local_fleet_covers_sibling_environments_and_independent_exclusions(
    monkeypatch: pytest.MonkeyPatch, platform: str, excluded: str | None, ssh_ready: bool,
) -> None:
    from agent_bridge import bridge_fleet_inventory as fleet
    from agent_bridge.agent_registry import AgentResolver
    from agent_bridge.topology import MachineConfig, SshEnvironment

    machine = MachineConfig(
        key="fixture-machine", display_name="Fixture", ssh_ready=ssh_ready,
        ssh_environments=[
            SshEnvironment(name="windows", alias="fixture-win", shell="pwsh"),
            SshEnvironment(name="wsl", alias="fixture-wsl"),
        ],
    )
    monkeypatch.setattr(
        "agent_bridge.agent_registry._detect_local_machine", lambda *_args: (machine, platform),
    )
    resolver = AgentResolver({}, {machine.key: machine})
    local_reads: list[str] = []
    contacts: list[str] = []

    def report(environment: str) -> dict[str, Any]:
        return {
            "version": 1, "identity_version": 2, "activity_version": 1,
            "activity_complete": True, "complete": True, "sources": {},
            "bridges": [{
                "handle": "native-" + environment, "session_id": "native-" + environment,
                "machine": machine.key, "namespace": "local", "project": "example",
                "directory": "/work/" + environment, "status": "running",
                "live": True, "active": True, "control": "registered",
            }],
        }

    async def local(_request: Any, **scope: Any) -> dict[str, Any]:
        assert scope == {"local_only": True}
        local_reads.append(platform)
        return report(platform)

    async def remote(host: str) -> dict[str, Any]:
        contacts.append(host)
        return report({"fixture-win": "windows", "fixture-wsl": "wsl"}[host])

    monkeypatch.setattr(fleet, "inventory", local)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        resolver=resolver, remote_operations=SimpleNamespace(bridge_inventory=remote),
    )))
    result = await fleet.declared_fleet_inventory(
        request, [excluded] if excluded else [], active=True,
    )
    local_alias = "fixture-win" if platform == "windows" else "fixture-wsl"
    sibling_alias = "fixture-wsl" if platform == "windows" else "fixture-win"
    sibling_platform = "wsl" if platform == "windows" else "windows"
    machine_excluded = excluded == machine.key
    assert local_reads == ([platform] if not machine_excluded and excluded != local_alias else [])
    assert contacts == (
        [sibling_alias] if not machine_excluded and ssh_ready and excluded != sibling_alias else []
    )
    expected = set()
    if not machine_excluded and excluded != local_alias:
        expected.add("native-" + platform)
    if not machine_excluded and ssh_ready and excluded != sibling_alias:
        expected.add("native-" + sibling_platform)
    assert {row["session_id"] for row in result["bridges"]} == expected
    assert result["complete"] is (excluded is None and ssh_ready)
    if machine_excluded:
        assert all(
            result["sources"]["hosts"][alias]["reason"] == "excluded"
            for alias in ("fixture-win", "fixture-wsl")
        )
    elif excluded:
        assert result["sources"]["hosts"][excluded]["reason"] == "excluded"
    if not ssh_ready:
        assert result["sources"]["hosts"][sibling_alias]["reason"] == "declared_route_not_ready"


@pytest.mark.asyncio
async def test_unknown_exclusion_refuses_before_contact() -> None:
    from agent_bridge.bridge_fleet_inventory import declared_fleet_inventory

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        resolver=SimpleNamespace(
            machines={}, _local_machine=SimpleNamespace(key="local"), namespace_resolvers={},
        ),
    )))
    with pytest.raises(ValueError, match="exclusion"):
        await declared_fleet_inventory(request, ["not-declared"])


@pytest.mark.asyncio
async def test_cached_provider_venue_exclusion_prevents_its_machine_contact(
    placement_state: Any,
) -> None:
    from agent_bridge.bridge_fleet_inventory import declared_fleet_inventory
    from agent_bridge.topology import MachineConfig, SshEnvironment

    state = placement_state
    state.resolver._local_machine = None
    state.resolver.machines = {
        key: MachineConfig(
            key=key, display_name=key, ssh_ready=True,
            ssh_environments=[SshEnvironment(name="linux", alias=key + "-profile")],
        )
        for key in ("venue-machine", "other")
    }
    roster = state.agent_roster_cache
    roster._entries["container"].rows[0]["machine_key"] = "venue-machine"
    roster._entries["container"].last_refreshed_monotonic = time.monotonic()
    roster._discovery_ever_ok = True
    roster._discovery_ok_at = time.monotonic()
    contacts = []

    async def remote(host: str) -> dict[str, Any]:
        contacts.append(host)
        return {
            "version": 1, "identity_version": 2, "activity_version": 1,
            "activity_complete": True, "bridges": [], "sources": {}, "complete": True,
        }

    state.remote_operations = SimpleNamespace(bridge_inventory=remote)
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    result = await declared_fleet_inventory(request, ["container:venue"], active=True)
    assert contacts == ["other"]
    for name in ("venue-machine", "container:venue"):
        assert result["sources"]["hosts"][name]["reason"] == "excluded"
    assert result["complete"] is False


@pytest.mark.asyncio
async def test_cancelling_declared_fleet_settles_reads_without_starting_queued_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import bridge_fleet_inventory as fleet

    started = asyncio.Event()
    contacts: list[str] = []
    finalized: list[str] = []
    owned: list[asyncio.Task[Any]] = []
    create_task = asyncio.create_task

    def tracked_task(coro: Any, **kwargs: Any) -> asyncio.Task[Any]:
        task = create_task(coro, **kwargs)
        owned.append(task)
        return task

    active_limit = fleet.HOST_CONCURRENCY
    all_hosts = [f"host-{index}" for index in range(active_limit + 1)]

    async def remote(host: str) -> dict[str, Any]:
        contacts.append(host)
        if len(contacts) == active_limit:
            started.set()
        try:
            await asyncio.Future()
        finally:
            finalized.append(host)
        raise AssertionError("blocked fleet read unexpectedly completed")

    queued_host = all_hosts[active_limit]
    active_host = all_hosts[0]
    admissions = {
        active_host: fleet._HostAdmission(
            consecutive_failures=1, retry_at=0.0, probing=False, last_reason="carrier_unavailable",
        ),
        queued_host: fleet._HostAdmission(
            consecutive_failures=1, retry_at=0.0, probing=False, last_reason="carrier_unavailable",
        ),
    }
    monkeypatch.setattr(asyncio, "create_task", tracked_task)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        resolver=SimpleNamespace(_local_machine=None),
        remote_operations=SimpleNamespace(bridge_inventory=remote),
        _fleet_host_admissions=admissions,
    )))
    caller = create_task(fleet._observe_hosts(
        request, all_hosts, deadline=60,
    ))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        assert admissions[active_host].probing is True
        assert admissions[queued_host].probing is False
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert len(owned) == active_limit + 1
        assert all(task.done() for task in owned)
        assert contacts == all_hosts[:active_limit]
        assert sorted(finalized) == sorted(contacts)
        assert admissions[active_host].probing is False
        assert admissions[queued_host].probing is False
        assert admissions[queued_host].admit(1.0) is True
    finally:
        caller.cancel()
        for task in owned:
            task.cancel()
        await asyncio.gather(caller, *owned, return_exceptions=True)


def test_registration_only_activity_stays_unknown_in_the_active_filter() -> None:
    from agent_bridge.bridge_inventory import project_bridges

    report = project_bridges([{
        "kind": "live", "handle": "native",
        "registration": {"session_id": "native", "status": "live"},
    }], {"extension": {"availability": "available"}}, active=True)
    assert report["bridges"] == []
    assert report["activity_complete"] is False
    assert report["complete"] is False
