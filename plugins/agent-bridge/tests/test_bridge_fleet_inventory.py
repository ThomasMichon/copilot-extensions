"""Fleet observations preserve host routes, source failures and passive reads."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from ssh_manager import Envelope, EnvelopeType
from test_worktree_metadata import metadata_boundary as metadata_boundary
from test_worktree_native_resume import boundary as boundary

from agent_bridge.bridge_fleet_inventory import _observe_hosts, fleet_inventory
from agent_bridge.remote_errors import RemoteBridgeError
from agent_bridge.remote_observation import read_observation
from agent_bridge.remote_operations import CarrierRequestRouter


def report(host: str, kind: str = "live") -> dict[str, Any]:
    return {
        "version": 1,
        "identity_version": 2,
        "host": host,
        "complete": True,
        "sources": {kind: {"availability": "available"}},
        "bridges": [
            {
                "handle": "same-worktree",
                "worktree_id": "same-worktree",
                "session_id": f"native-{host}",
                "machine": host,
                "project": "demo",
                "status": "running",
                "live": True,
                "control": "registered",
                "sources": [kind],
                "route": {"handle": f"native-{host}", "kind": kind},
            }
        ],
    }


@pytest.mark.asyncio
async def test_focused_fleet_read_preserves_retained_managed_expansion() -> None:
    calls: list[dict[str, Any]] = []

    def retained_inventory(**options: Any) -> dict[str, Any]:
        calls.append(options)
        return {**report("host-a"), "identity_version": 3}

    async def remote(host: str, **options: Any) -> dict[str, Any]:
        assert host == "host-a"
        return await read_observation(
            "bridge.inventory", options,
            lambda: cast(Any, SimpleNamespace(_list_bridges=retained_inventory)),
        )

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        resolver=SimpleNamespace(_local_machine=None),
        remote_operations=SimpleNamespace(bridge_inventory=remote),
    )))
    observed = await _observe_hosts(
        request, ["host-a"], activity_focus="native-host-a", include_retained_managed=True,
    )
    assert observed["host-a"]["retained_complete"] is True
    assert calls == [{
        "all_projects": True, "local_only": True, "identity_version": 3,
        "include_retained_managed": True, "activity_focus": "native-host-a",
    }]


@pytest.mark.asyncio
async def test_unattributed_live_host_remains_an_identity_gap_in_fleet() -> None:
    async def remote(host: str) -> dict[str, Any]:
        value = report(host, "session_host")
        value.update(activity_version=1, activity_complete=False)
        value["bridges"][0].update(
            handle="host-instance:example", session_id=None, worktree_id=None, project=None,
            active=None, hosting="session_host", activity_reason="native_identity_unconfirmed",
            route={"handle": "host-instance:example", "kind": "session_host"},
        )
        return value

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        resolver=SimpleNamespace(_local_machine=None),
        remote_operations=SimpleNamespace(bridge_inventory=remote),
    )))
    result = await fleet_inventory(request, ["host-a"], active=True, coverage=True)
    assert not result["bridges"] and result["activity_complete"] is False
    (candidate,) = result["unlisted_live"]
    assert candidate["hosting"] == "session_host"
    assert candidate["activity_reason"] == "native_identity_unconfirmed"
    assert candidate["worktree_id"] is None


@pytest.mark.asyncio
async def test_five_hosts_include_local_managed_remote_registered_and_standalone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import bridge_fleet_inventory as fleet

    calls = []

    async def local(_request: Any, **kwargs: Any) -> dict[str, Any]:
        assert kwargs == {"local_only": True}
        calls.append("host-a")
        return report("host-a", "managed")

    async def remote(host: str) -> dict[str, Any]:
        calls.append(host)
        return report(host, "session_host" if host == "host-e" else "live")

    monkeypatch.setattr(fleet, "inventory", local)
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(_local_machine=SimpleNamespace(key="host-a")),
                remote_operations=SimpleNamespace(bridge_inventory=remote),
            )
        )
    )
    result = await fleet_inventory(request, ["host-a", "host-b", "host-c", "host-d", "host-e"])
    assert set(calls) == {f"host-{letter}" for letter in "abcde"}
    assert result["complete"] is True
    assert len(result["bridges"]) == 5
    assert {row["route"]["host"] for row in result["bridges"]} == set(calls)
    assert {source for row in result["bridges"] for source in row["sources"]} == {
        "managed",
        "live",
        "session_host",
    }


@pytest.mark.asyncio
async def test_failed_or_old_host_keeps_positives_and_explicit_incomplete_evidence() -> None:
    async def remote(host: str) -> dict[str, Any]:
        if host == "old-host":
            raise RemoteBridgeError(501, "unsupported_operation", "older carrier")
        return report(host)

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(_local_machine=None),
                remote_operations=SimpleNamespace(bridge_inventory=remote),
            )
        )
    )
    result = await fleet_inventory(request, ["host-b", "old-host"])
    assert result["complete"] is False
    (row,) = result["bridges"]
    assert row["route"]["host"] == "host-b"
    assert result["sources"]["hosts"]["old-host"]["reason"] == "unsupported_operation"


@pytest.mark.asyncio
async def test_timeout_keeps_other_hosts_without_exceeding_the_read_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import bridge_fleet_inventory as fleet

    monkeypatch.setattr(fleet, "HOST_TIMEOUT", 0.01)

    async def remote(host: str) -> dict[str, Any]:
        if host == "slow-host":
            await asyncio.Event().wait()
        return report(host)

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(_local_machine=None),
                remote_operations=SimpleNamespace(bridge_inventory=remote),
            )
        )
    )
    result = await fleet_inventory(request, ["host-b", "slow-host"])
    (row,) = result["bridges"]
    assert row["route"]["host"] == "host-b"
    assert result["complete"] is False
    assert result["sources"]["hosts"]["slow-host"]["availability"] == "unavailable"


@pytest.mark.asyncio
async def test_seven_hosts_fan_out_concurrently_in_one_wave() -> None:
    hosts = [f"host-{index}" for index in range(7)]
    entered: set[str] = set()
    all_entered = asyncio.Event()

    async def remote(host: str) -> dict[str, Any]:
        entered.add(host)
        if len(entered) == len(hosts):
            all_entered.set()
        await asyncio.wait_for(all_entered.wait(), timeout=2.0)
        return report(host)

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(_local_machine=None),
                remote_operations=SimpleNamespace(bridge_inventory=remote),
            )
        )
    )
    result = await fleet_inventory(request, hosts)
    assert result["complete"] is True
    assert entered == set(hosts)
    assert len(result["bridges"]) == len(hosts)


@pytest.mark.asyncio
async def test_multihost_unreachable_cooldown_fast_fails_and_recovers_without_blocking_single_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import bridge_fleet_inventory as fleet

    now = 1000.0
    monkeypatch.setattr(fleet, "time", SimpleNamespace(monotonic=lambda: now))
    calls: list[str] = []
    offline_mode = {"fail": True}

    async def remote(host: str) -> dict[str, Any]:
        calls.append(host)
        if host == "offline-host" and offline_mode["fail"]:
            raise RemoteBridgeError(503, "carrier_unavailable", "host unreachable")
        if host == "old-host":
            raise RemoteBridgeError(501, "unsupported_operation", "older carrier")
        return report(host)

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(_local_machine=None),
                remote_operations=SimpleNamespace(bridge_inventory=remote),
            )
        )
    )
    # First multi-host sweep probes all hosts and records cooldown only for unreachable errors.
    first = await fleet_inventory(request, ["host-ok", "offline-host", "old-host"])
    assert calls == ["host-ok", "offline-host", "old-host"]
    assert first["sources"]["hosts"]["offline-host"]["reason"] == "carrier_unavailable"
    assert first["sources"]["hosts"]["old-host"]["reason"] == "unsupported_operation"

    # Inside the initial 30s cooldown, multi-host sweep fast-fails offline-host without probing it,
    # while non-unreachable errors (old-host) and healthy hosts still probe normally.
    calls.clear()
    now += 15.0
    second = await fleet_inventory(request, ["host-ok", "offline-host", "old-host"])
    assert calls == ["host-ok", "old-host"]
    assert second["sources"]["hosts"]["offline-host"] == {
        "availability": "unavailable",
        "reason": "carrier_unavailable",
        "complete": False,
    }
    assert len(second["bridges"]) == 1

    # Explicit single-host query bypasses multi-host cooldown and probes live.
    calls.clear()
    single = await fleet_inventory(request, ["offline-host"])
    assert calls == ["offline-host"]
    assert single["sources"]["hosts"]["offline-host"]["reason"] == "carrier_unavailable"

    # After exponential cooldown (2nd failure -> 60s), a recovery probe runs and clears cooldown.
    calls.clear()
    now += 59.0
    still_cooled = await fleet_inventory(request, ["host-ok", "offline-host"])
    assert calls == ["host-ok"]
    assert still_cooled["sources"]["hosts"]["offline-host"]["availability"] == "unavailable"

    calls.clear()
    offline_mode["fail"] = False
    now += 1.0
    recovered = await fleet_inventory(request, ["host-ok", "offline-host"])
    assert calls == ["host-ok", "offline-host"]
    assert recovered["complete"] is True
    assert recovered["sources"]["hosts"]["offline-host"]["availability"] == "available"
    assert len(recovered["bridges"]) == 2


def test_unreachable_cooldown_saturates_after_many_consecutive_failures() -> None:
    from agent_bridge import bridge_fleet_inventory as fleet

    entry = fleet._HostAdmission()
    for index in range(2000):
        now = 1000.0 + index
        entry.record_unreachable(now, "carrier_unavailable")
        assert entry.probing is False
        assert entry.retry_at is not None
        assert entry.retry_at <= now + fleet.HOST_FAILURE_COOLDOWN_MAX
    assert entry.retry_at == (1000.0 + 1999) + fleet.HOST_FAILURE_COOLDOWN_MAX


def test_client_explicit_host_timeout_preserves_legacy_four_reader_daemon_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.client import BridgeClient
    from agent_bridge.protocol import HTTP_PROTOCOL_MIN_SUPPORTED, HTTP_PROTOCOL_VERSION

    client = BridgeClient("http://127.0.0.1:9999", "test-token")
    seen_timeouts: list[float | None] = []

    def fake_request(
        method: str, path: str, body: dict[str, Any] | None = None, **kwargs: Any,
    ) -> dict[str, Any]:
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED,
                "capabilities": {"bridge_inventory": 2},
            }
        seen_timeouts.append(kwargs.get("request_timeout"))
        return {
            "version": 1, "identity_version": 2, "bridges": [],
            "sources": {"hosts": {}}, "complete": True,
        }

    monkeypatch.setattr(client, "_request", fake_request)
    hosts = [f"host-{index}" for index in range(16)]
    client.list_bridges(all_projects=True, hosts=hosts)
    assert seen_timeouts == [70.0]


@pytest.mark.asyncio
async def test_equal_handles_in_different_paths_do_not_merge_across_daemons() -> None:
    async def remote(host: str) -> dict[str, Any]:
        value = report("execution-host")
        value["bridges"][0]["directory"] = f"/work/{host}"
        return value

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(_local_machine=None),
                remote_operations=SimpleNamespace(bridge_inventory=remote),
            )
        )
    )
    result = await fleet_inventory(request, ["controller-a", "controller-b"])
    assert len(result["bridges"]) == 2
    assert result["complete"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicting_head", [False, True])
@pytest.mark.parametrize("location_kind", ["worktree", "anchor"])
async def test_mixed_worktree_evidence_reconciles_by_native_identity(
    conflicting_head: bool, location_kind: str,
) -> None:
    from agent_bridge.bridge_inventory import BridgeSelectionError, select_bridge

    async def remote(host: str) -> dict[str, Any]:
        value = report("execution-host", "live" if host == "registration" else "managed")
        row = value["bridges"][0]
        if host == "registration":
            row.update(
                handle="native-execution-host",
                worktree_id=None,
                registered_session_id="native-execution-host",
                location_kind="anchor", hosting="cli", transport="unknown",
            )
        else:
            row.update(
                managed_session_id=f"managed-{host}",
                location_kind=location_kind, hosting="acp", transport="ssh",
                transport_host="execution-host",
            )
            if conflicting_head and host == "controller-b":
                row["session_id"] = "different-native"
        return value

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(_local_machine=None),
                remote_operations=SimpleNamespace(bridge_inventory=remote),
            )
        )
    )
    hosts = ["registration", "controller-a", "controller-b"]
    for selected in (hosts, list(reversed(hosts))):
        result = await fleet_inventory(request, selected)
        (row,) = result["bridges"]
        assert row["worktree_id"] == "same-worktree"
        assert {route["host"] for route in row["routes"]} == set(hosts)
        for alias in ("native-execution-host", "same-worktree", "managed-controller-a"):
            if conflicting_head:
                with pytest.raises(BridgeSelectionError) as refused:
                    select_bridge(result, alias)
                assert (refused.value.status, refused.value.reason) == (
                    409, "ambiguous_bridge_selector",
                )
                assert result["complete"] is False
            else:
                assert select_bridge(result, alias)["bridge"] is row
                assert row["route"]["host"] == "registration"
                assert row["location_kind"] == location_kind
                assert row["hosting"] == "acp"
                assert row["transport"] == "ssh"
                assert row["transport_host"] == "execution-host"
                assert result["complete"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("retained", [False, True])
async def test_workspace_owner_and_retained_managed_evidence_fill_registration_metadata(
    retained: bool,
) -> None:
    async def remote(host: str) -> dict[str, Any]:
        kind = {"a-managed": "managed", "m-registration": "live", "z-owner": "worktrees"}[host]
        value = report("execution-host", kind)
        row = value["bridges"][0]
        if host == "m-registration":
            row.update(
                handle="native-execution-host", worktree_id=None,
                registered_session_id="native-execution-host",
                location_kind="anchor", hosting="cli", transport="unknown",
            )
        elif host == "a-managed":
            # Managed-only projection infers a worktree even for an anchor.
            row.update(location_kind="worktree", hosting="acp", transport="ssh",
                       transport_host="execution-host")
            if retained:
                row.update(retained_managed_session_id="managed-a", live=False,
                           status="dormant")
            else:
                row["managed_session_id"] = "managed-a"
        else:
            row.update(location_kind="anchor", hosting="unknown", transport="unknown")
        return value

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(_local_machine=None),
                remote_operations=SimpleNamespace(bridge_inventory=remote),
            )
        )
    )
    hosts = ["a-managed", "m-registration", "z-owner"]
    for selected in (hosts, list(reversed(hosts))):
        result = await fleet_inventory(request, selected)
        (row,) = result["bridges"]
        assert row["route"]["host"] == "m-registration"
        assert row["worktree_id"] == "same-worktree"
        assert row["location_kind"] == "anchor"
        assert (row["hosting"], row["transport"], row["transport_host"]) == (
            "acp", "ssh", "execution-host",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_key", ["machine", "project", "namespace", "directory", "worktree_id"])
async def test_native_alias_does_not_override_conflicting_scope(scope_key: str) -> None:
    from agent_bridge.bridge_inventory import BridgeSelectionError, select_bridge

    async def remote(host: str) -> dict[str, Any]:
        value = report("execution-host")
        row = value["bridges"][0]
        row.update(namespace="local", directory="/work/topic")
        if host == "controller-b":
            row[scope_key] = "different"
        elif scope_key != "worktree_id":
            row["worktree_id"] = None
        return value

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(_local_machine=None),
                remote_operations=SimpleNamespace(bridge_inventory=remote),
            )
        )
    )
    result = await fleet_inventory(request, ["controller-a", "controller-b"])
    assert len(result["bridges"]) == 2
    with pytest.raises(BridgeSelectionError) as refused:
        select_bridge(result, "native-execution-host")
    assert refused.value.status == 409


@pytest.mark.asyncio
async def test_native_alias_with_multiple_workspace_assignments_remains_ambiguous() -> None:
    from agent_bridge.bridge_inventory import BridgeSelectionError, select_bridge

    async def remote(host: str) -> dict[str, Any]:
        value = report("execution-host")
        value["bridges"][0]["worktree_id"] = None if host == "registration" else host
        return value

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(_local_machine=None),
                remote_operations=SimpleNamespace(bridge_inventory=remote),
            )
        )
    )
    hosts = ["registration", "workspace-a", "workspace-b"]
    for selected in (hosts, list(reversed(hosts))):
        result = await fleet_inventory(request, selected)
        assert len(result["bridges"]) == 3
        with pytest.raises(BridgeSelectionError) as refused:
            select_bridge(result, "native-execution-host")
        assert refused.value.status == 409


@pytest.mark.asyncio
async def test_live_duplicate_reconciliation_is_independent_of_host_order() -> None:
    async def remote(host: str) -> dict[str, Any]:
        value = report("execution-host", "managed" if host == "old-controller" else "live")
        row = value["bridges"][0]
        if host == "old-controller":
            row.update(
                status="dormant", live=False, control="unavailable", control_reason="not_running"
            )
        return value

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(_local_machine=None),
                remote_operations=SimpleNamespace(bridge_inventory=remote),
            )
        )
    )
    for hosts in (
        ["old-controller", "current-controller"],
        ["current-controller", "old-controller"],
    ):
        result = await fleet_inventory(request, hosts, live=True)
        (row,) = result["bridges"]
        assert row["live"] is True
        assert row["status"] == "running"
        assert row["control"] == "registered"
        assert row["route"]["host"] == "current-controller"
        assert set(row["sources"]) == {"managed", "live"}
        assert result["complete"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("managed_live", [False, True])
async def test_selector_preserves_only_aliases_of_the_reconciled_native_head(
    managed_live: bool,
) -> None:
    from agent_bridge.bridge_inventory import BridgeSelectionError, select_bridge

    async def remote(host: str) -> dict[str, Any]:
        value = report("execution-host", "live" if host == "registration" else "managed")
        row = value["bridges"][0]
        if host == "registration":
            row["registered_session_id"] = row["session_id"]
        else:
            row.update(
                live=managed_live,
                status="running" if managed_live else "dormant",
                control="unavailable",
                route={"handle": f"managed-{host}", "kind": "managed"},
                identity_aliases=[f"secondary-{host}"],
            )
            row["managed_session_id" if managed_live else "retained_managed_session_id"] = (
                f"managed-{host}"
            )
            if host == "old-controller":
                row.update(session_id="previous-native", live=False, status="dormant")
        return value

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(_local_machine=None),
                remote_operations=SimpleNamespace(bridge_inventory=remote),
            )
        )
    )
    hosts = ["registration", "controller-a", "controller-b", "old-controller"]
    for selected_hosts in (hosts, list(reversed(hosts))):
        result = await fleet_inventory(request, selected_hosts)
        (row,) = result["bridges"]
        assert row["route"]["host"] == "registration"
        for alias in (
            "same-worktree",
            "native-execution-host",
            "managed-controller-a",
            "managed-controller-b",
            "secondary-controller-a",
            "secondary-controller-b",
        ):
            assert select_bridge(result, alias)["bridge"] is row
        for alias in ("previous-native", "managed-old-controller", "secondary-old-controller"):
            with pytest.raises(BridgeSelectionError) as refused:
                select_bridge(result, alias)
            assert refused.value.status == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, True])
async def test_selector_rejects_conflicting_heads_from_different_hosts(live: bool) -> None:
    from agent_bridge.bridge_inventory import BridgeSelectionError, select_bridge

    async def remote(host: str) -> dict[str, Any]:
        value = report("execution-host", "managed")
        value["bridges"][0].update(
            session_id=f"native-{host}",
            live=live,
            status="running" if live else "dormant",
            control="unavailable",
        )
        value["bridges"][0]["managed_session_id" if live else "retained_managed_session_id"] = (
            f"managed-{host}"
        )
        return value

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(_local_machine=None),
                remote_operations=SimpleNamespace(bridge_inventory=remote),
            )
        )
    )
    for hosts in (["controller-a", "controller-b"], ["controller-b", "controller-a"]):
        result = await fleet_inventory(request, hosts)
        for alias in (
            "same-worktree",
            "native-controller-a",
            "native-controller-b",
            "managed-controller-a",
            "managed-controller-b",
        ):
            with pytest.raises(BridgeSelectionError) as refused:
                select_bridge(result, alias)
            assert (refused.value.status, refused.value.reason) == (
                409,
                "ambiguous_bridge_selector",
            )


@pytest.mark.asyncio
async def test_previous_v1_host_cannot_certify_a_missing_managed_alias() -> None:
    from agent_bridge.bridge_inventory import BridgeSelectionError, select_bridge

    async def remote(_host: str) -> dict[str, Any]:
        value = report("execution-host")
        value.pop("identity_version")
        return value

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=SimpleNamespace(_local_machine=None),
                remote_operations=SimpleNamespace(bridge_inventory=remote),
            )
        )
    )
    result = await fleet_inventory(request, ["previous-controller"])
    assert result["complete"] is False
    assert result["sources"]["hosts"]["previous-controller"]["identity_complete"] is False
    assert select_bridge(result, "native-execution-host")["complete"] is False
    with pytest.raises(BridgeSelectionError) as refused:
        select_bridge(result, "managed-alias")
    assert (refused.value.status, refused.value.reason) == (503, "bridge_inventory_incomplete")


@pytest.mark.asyncio
async def test_carrier_inventory_reads_only_local_sources_without_recursive_fanout() -> None:
    calls = []

    def listing(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return report("host-b", "managed")

    client = cast(Any, SimpleNamespace(list_bridges=listing))
    router = CarrierRequestRouter(lambda: client)
    response = await router(
        Envelope(
            EnvelopeType.REQUEST,
            payload={"version": 1, "operation": "bridge.inventory"},
        )
    )
    assert calls == [{"all_projects": True, "local_only": True}]
    assert isinstance(response, Envelope)
    assert response.payload["result"]["bridges"][0]["session_id"] == "native-host-b"


def test_http_inventory_uses_the_same_serialized_local_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import bridge_inventory
    from agent_bridge.worktree_native_resume import router

    calls = []

    async def local(_request: Any, **scope: Any) -> dict[str, Any]:
        calls.append(scope)
        return report("host-a")

    monkeypatch.setattr(bridge_inventory, "inventory", local)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        response = client.get("/api/v1/bridges?project=demo&live=true")
    assert response.status_code == 200
    assert calls == [
        {
            "local_only": False,
            "project": "demo",
            "machine": None,
            "namespace": None,
            "status": None,
            "live": True,
        }
    ]
    assert response.json()["bridges"][0]["session_id"] == "native-host-a"


@pytest.mark.parametrize("fresh_successor_log", [False, True])
def test_native_represented_snapshot_refuses_preselection_aliased_content(
    metadata_boundary: Any,
    fresh_successor_log: bool,
) -> None:
    from agent_bridge.live_representation import LiveEventStore
    from agent_bridge.routes.live_sessions import router

    bound = metadata_boundary
    store = LiveEventStore()
    app = FastAPI()
    app.state = bound.request.app.state
    app.state.live_event_store = store
    app.include_router(router)
    bound.db.create_cli_mode_reservation(bound.entry.id, now=time.time())
    for session_id in ("old", "new"):
        assert (
            bound.db.register_live_session(
                session_id,
                machine=bound.entry.machine,
                cwd=bound.entry.path,
                worktree_id=bound.entry.id,
                repo="example-project",
                branch=None,
                pid=123,
                process_started_at=100.0,
                role=None,
                now=time.time(),
            )
            == "live"
        )
        if session_id == "old" or fresh_successor_log:
            log = store.get_or_create(session_id)
            log.append("agent_message", {"text": f"{session_id}-only answer"})
            log.append("turn_complete", {})
    assert bound.db.get_live_session("old")["session_id"] == "new"
    store.alias("old", "new")
    with TestClient(app) as http:
        legacy = http.get("/api/v1/live-sessions/new/result")
        assert legacy.status_code == 200
        assert "old-only answer" in legacy.text
        for session_id in ("old", "new"):
            native = http.get(
                f"/api/v1/live-sessions/{session_id}/result",
                params={"native_only": "true"},
            )
            assert native.status_code == 409
            assert "content-origin" in native.text
            assert "old-only answer" not in native.text
        assert "old-only answer" in http.get("/api/v1/live-sessions/new/result").text


def test_native_represented_snapshot_refuses_alias_during_projection(
    metadata_boundary: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import native_result_snapshot as native
    from agent_bridge.live_representation import LiveEventStore
    from agent_bridge.result_snapshot import build_represented_result_snapshot
    from agent_bridge.routes.live_sessions import router

    bound = metadata_boundary
    store = LiveEventStore()
    app = FastAPI()
    app.state = bound.request.app.state
    app.state.live_event_store = store
    app.include_router(router)
    bound.db.create_cli_mode_reservation(bound.entry.id, now=time.time())

    def register(session_id: str) -> None:
        assert (
            bound.db.register_live_session(
                session_id,
                machine=bound.entry.machine,
                cwd=bound.entry.path,
                worktree_id=bound.entry.id,
                repo="example-project",
                branch=None,
                pid=123,
                process_started_at=100.0,
                role=None,
                now=time.time(),
            )
            == "live"
        )
        log = store.get_or_create(session_id)
        log.append("agent_message", {"text": f"{session_id}-only answer"})
        log.append("turn_complete", {})

    register("old")
    original = build_represented_result_snapshot
    projections: list[str] = []

    def alias_during_projection(**kwargs: Any) -> Any:
        if not projections:
            register("new")
            store.alias("old", "new")
        projections.append(kwargs["registration"]["session_id"])
        return original(**kwargs)

    monkeypatch.setattr(native, "legacy_represented_snapshot", alias_during_projection)
    with TestClient(app) as http:
        response = http.get(
            "/api/v1/live-sessions/old/result",
            params={"native_only": "true"},
        )
        assert response.status_code == 409
        assert "new-only answer" not in response.text
        legacy = http.get("/api/v1/live-sessions/new/result")
        assert legacy.status_code == 200
        assert "old-only answer" in legacy.text and "new-only answer" in legacy.text
    assert projections == ["old", "new"]


@pytest.mark.parametrize(
    ("capability", "native_identity"),
    [
        (0, False),
        (1, False),
        (2, False),
        (2, True),
    ],
)
@pytest.mark.parametrize(
    ("operation", "represented", "recreate"),
    [
        ("list", True, None),
        ("show", True, None),
        ("read", True, None),
        ("wait", True, None),
        ("read", False, None),
        ("wait", False, None),
        ("read", False, "before"),
        ("wait", False, "before"),
        ("read", False, "during"),
        ("wait", False, "during"),
        ("read", False, "after"),
        ("wait", False, "after"),
    ],
)
def test_source_cli_negotiates_and_reads_real_inventory_without_native_execution(
    metadata_boundary: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    capability: int,
    native_identity: bool,
    operation: str,
    represented: bool,
    recreate: str | None,
) -> None:
    import json

    from agent_bridge import __main__ as cli
    from agent_bridge.client import BridgeClient, BridgeClientError
    from agent_bridge.events import EventLog
    from agent_bridge.live_representation import LiveEventStore
    from agent_bridge.protocol import HTTP_PROTOCOL_MIN_SUPPORTED, HTTP_PROTOCOL_VERSION
    from agent_bridge.routes.live_sessions import router as live_router
    from agent_bridge.routes.sessions import router as owned_router
    from agent_bridge.session_manager import Session
    from agent_bridge.session_status import SessionStatus
    from agent_bridge.transport import SpawnTarget
    from agent_bridge.worktree_native_resume import router

    bound = metadata_boundary
    selected_native = "native-real"
    if represented:
        bound.db.register_live_session(
            "native-real",
            machine=bound.entry.machine,
            cwd=bound.entry.path,
            worktree_id=bound.entry.id,
            repo="example-project",
            branch=None,
            pid=None,
            role=None,
            now=time.time(),
        )
        bound.db.update_live_turn_state(
            "native-real",
            turn_state="idle",
            last_activity_at=time.time(),
        )
    else:
        session = Session(
            "managed-real",
            "fixture",
            SpawnTarget(
                type="local",
                cwd=bound.entry.path,
                worktree_id=bound.entry.id,
                project="example-project",
            ),
            "example",
        )
        session.acp_session_id = "native-real"
        session.status = SessionStatus.IDLE
        bound.db.create_session(
            session.session_id,
            session.name,
            session.agent_name,
            session.target.cwd,
            "local",
            "idle",
            time.time(),
            acp_session_id=session.acp_session_id,
        )
        session.event_log = EventLog(db=bound.db, session_id=session.session_id)
        bound.manager._sessions[session.session_id] = session
        if recreate == "after":
            bound.db.create_turn(session.session_id, 0, "old prompt", time.time())
            bound.db.update_turn(
                session.session_id,
                0,
                response_text="previous native answer",
                stop_reason="end_turn",
                completed_at=time.time(),
            )
            session.turn_count = 1
            session.event_log.append("agent_message", {"text": "previous native answer"})
            session.event_log.append("turn_complete", {"stop_reason": "end_turn"})
            selected_native = "native-replacement"
            session.acp_session_id = selected_native
            bound.db.update_session_acp_id(session.session_id, selected_native)
            session.event_log.append(
                "acp_resume_recreated",
                {
                    "old_acp_session_id": "native-real",
                    "new_acp_session_id": selected_native,
                    "context_dropped": True,
                },
            )
    app = FastAPI()
    app.state = bound.request.app.state
    app.state.live_event_store = LiveEventStore()
    app.include_router(router)
    app.include_router(live_router)
    app.include_router(owned_router)
    calls = []

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "protocol_version": HTTP_PROTOCOL_VERSION,
            "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED,
            "capabilities": {
                **({"bridge_inventory": capability} if capability else {}),
                **({"result_native_identity": 1} if native_identity else {}),
            },
        }

    bridge = BridgeClient("http://testserver", "fixture-token")
    with TestClient(app) as http:

        def request(method: str, path: str, **kwargs: Any) -> Any:
            calls.append(path)
            if recreate in {"before", "during"} and path == "/api/v1/sessions/managed-real/result":
                current = bound.manager._sessions["managed-real"]
                if recreate == "before":
                    current.acp_session_id = "native-replacement"
                else:
                    original_state = current.public_state

                    def recreate_state() -> Any:
                        current.acp_session_id = "native-replacement"
                        return original_state()

                    monkeypatch.setattr(current, "public_state", recreate_state)
            response = http.request(method, path, params=kwargs.get("params"))
            if response.is_error:
                raise BridgeClientError(response.status_code, response.json()["detail"])
            response.raise_for_status()
            return response.json()

        monkeypatch.setattr(bridge, "_request", request)
        monkeypatch.setattr(cli, "_sender_repo", lambda: "example-project")
        monkeypatch.setattr(
            cli,
            "_get_client",
            lambda **kwargs: (
                bridge
                if kwargs.get("ensure") is False
                else pytest.fail("passive inventory read attempted to ensure the runtime")
            ),
        )
        argv = [
            "--project",
            "example-project",
            "--json",
            operation,
            *([selected_native] if operation != "list" else []),
        ]
        if operation in {"read", "wait"}:
            argv.append("--bridge")
        supported = capability >= (1 if operation == "list" else 2)
        observation = operation in {"read", "wait"}
        if (
            supported
            and (not observation or native_identity)
            and recreate not in {"before", "during"}
        ):
            cli.main(argv)
            result = json.loads(capsys.readouterr().out)
            if operation in {"read", "wait"}:
                payload = result["snapshot"] if operation == "wait" else result
                expected_id = "native-real" if represented else "managed-real"
                assert payload["identity"]["snapshot_session_id"] == expected_id
                assert payload["identity"]["native_session_id"] == selected_native
                assert payload["fidelity"]["level"] == "reduced"
                assert payload["fidelity"]["event_retention"] == (
                    "process_lifetime" if represented else "durable"
                )
                if recreate == "after":
                    assert payload["latest_result"]["availability"] == "unsupported_for_target"
                    assert not payload["incremental"]["items"]
                    assert "previous native answer" not in json.dumps(payload)
                    legacy = http.get("/api/v1/sessions/managed-real/result").json()
                    assert legacy["latest_result"]["value"]["text"] == "previous native answer"
                    assert legacy["fidelity"]["level"] == "full"
                    assert (
                        bound.db.get_turn("managed-real", 0)["response_text"]
                        == "previous native answer"
                    )
                if operation == "wait":
                    assert result["reason"] == "idle"
                    assert result["settled"] is True
                result_path = (
                    "/api/v1/live-sessions/native-real/result"
                    if represented
                    else "/api/v1/sessions/managed-real/result"
                )
                assert result_path in calls
                assert all(
                    path
                    in {
                        "/health",
                        "/api/v1/bridges",
                        "/api/v1/live-sessions/native-real",
                        result_path,
                    }
                    for path in calls
                )
            else:
                row = result["bridge"] if operation == "show" else result["bridges"][0]
                assert row["session_id"] == "native-real"
                assert row["worktree_id"] == bound.entry.id
                assert row["control"] == "registered"
                expected_calls = ["/health", "/api/v1/bridges"]
                if operation == "show" and capability == 2:
                    expected_calls.append("/health")
                assert calls == expected_calls
        else:
            with pytest.raises(SystemExit) as refused:
                cli.main(argv)
            assert refused.value.code == 1
            captured = capsys.readouterr()
            assert not captured.out
            if not supported:
                assert calls == ["/health"]
                assert "bridge_inventory" in captured.err
            elif not native_identity:
                assert "/api/v1/bridges" in calls
                assert not any(path.endswith("/result") for path in calls)
                assert "result_native_identity" in captured.err
            else:
                assert recreate
                assert calls[-1] == "/api/v1/sessions/managed-real/result"
                assert "bridge_observation_identity_changed" in captured.err
    bound.manager.start_session.assert_not_called()
    bound.manager.resume_session.assert_not_called()
    assert not bound.calls
