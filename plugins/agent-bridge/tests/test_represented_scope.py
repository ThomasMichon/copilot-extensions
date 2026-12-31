"""Represented consumers share cached owner identity without registration repair."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
import json
import time
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.agent_registry_common import AgentConfig
from agent_bridge.db import Database
from agent_bridge.live_peer_address import caller_reply_address
from agent_bridge.live_representation import LiveEventStore
from agent_bridge.routes import live_sessions, session_observations, worktrees
from agent_bridge.routes.worktree_entry import WorktreeEntry
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget


@pytest.fixture
def represented(tmp_db: Database, session_manager: SessionManager) -> Iterator[SimpleNamespace]:
    app = FastAPI()
    app.state.db = tmp_db
    app.state.session_manager = session_manager
    session_manager._generation_id = "generation-1"
    app.state.live_event_store = LiveEventStore()
    app.state.resolver = SimpleNamespace(
        agents={},
        inventory_sources={"inventory:demo": AgentConfig("inventory:demo", project="demo")},
        _local_machine=SimpleNamespace(key="host-a"),
    )
    cache = worktrees.WorktreeDiscoveryCache()
    cache._cache = {"inventory:demo": [
        WorktreeEntry(
            "workspace", "inventory:demo", "host-a", "/fixture", "dev", "active",
            last_session_id="native-1",
        ),
    ]}
    app.state.worktree_discovery_cache = cache
    tmp_db.register_live_session(
        "native-1", machine=None, cwd="/fixture", worktree_id=None, repo=None,
        branch=None, pid=None, role=None, now=time.time(),
    )
    app.state.live_event_store.ingest(
        "native-1", [{"id": "event-1", "type": "assistant.turn_start", "data": {}}],
    )
    app.include_router(live_sessions.router)
    app.include_router(session_observations.router)
    with TestClient(app) as client:
        yield SimpleNamespace(app=app, db=tmp_db, cache=cache, client=client)


@pytest.mark.parametrize("handle", [
    "native-1", "workspace", "live:host-a:demo:workspace", "live:HOST-A:DEMO:workspace",
])
def test_http_resolver_composes_exact_cached_owner_without_writing_registration(represented: SimpleNamespace, handle: str) -> None:
    before = represented.db.get_live_session("native-1")
    response = represented.client.get("/api/v1/live-sessions/resolve", params={"handle": handle})
    assert response.status_code == 200, response.text
    row = response.json()
    assert (row["session_id"], row["machine"], row["repo"], row["worktree_id"]) == (
        "native-1", "host-a", "demo", "workspace",
    )
    assert represented.db.get_live_session("native-1") == before
    assert represented.cache._refresh.task is None


def test_scoped_observer_uses_the_same_exact_owner_and_retained_log(represented: SimpleNamespace) -> None:
    before = represented.db.get_live_session("native-1")
    response = represented.client.get(
        "/api/v1/session-observations/native-1",
        params={"contract_version": "1", "project": "demo", "worktree_id": "workspace"},
    )
    assert response.status_code == 200
    assert '"kind":"snapshot"' in response.text, response.text
    assert '"project":"demo"' in response.text
    assert '"worktree_id":"workspace"' in response.text
    assert represented.db.get_live_session("native-1") == before
    assert represented.cache._refresh.task is None


def test_automatic_reply_uses_the_composed_host_project_and_worktree(represented: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_live_peer_address import _HttpClient

    client = _HttpClient(represented.app)
    monkeypatch.setattr(client, "daemon_supports", lambda _: True)
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "native-1")
    address = caller_reply_address(argparse.Namespace(), lambda: client, lambda: "workspace")
    assert address == "live:host-a:demo:workspace"


def test_member_repository_does_not_replace_the_canonical_peer_project(represented: SimpleNamespace) -> None:
    represented.db.execute_write(
        "UPDATE live_sessions SET repo=? WHERE session_id=?", ("member/repository", "native-1"),
    )
    response = represented.client.get(
        "/api/v1/live-sessions/resolve", params={"handle": "live:host-a:demo:workspace"},
    )
    assert response.status_code == 200 and response.json()["repo"] == "demo"
    assert represented.db.get_live_session("native-1")["repo"] == "member/repository"


@pytest.mark.parametrize("qualified_peer", [False, True])
@pytest.mark.parametrize("machine,project", [
    ("host-a", "member/repository"), ("host-b", "demo"),
])
def test_fully_scoped_registration_cannot_bypass_owner_qualification_mismatch(
    represented: SimpleNamespace, qualified_peer: bool, machine: str, project: str,
) -> None:
    represented.db.execute_write(
        "UPDATE live_sessions SET machine=?, repo=?, worktree_id=? WHERE session_id=?",
        (machine, project, "workspace", "native-1"),
    )
    before = represented.db.get_live_session("native-1")
    response = represented.client.get(
        "/api/v1/live-sessions/resolve",
        params={
            "handle": f"live:{machine}:{project}:workspace",
            "qualified_peer": str(qualified_peer).lower(),
        },
    )
    assert response.status_code == 404, response.text
    assert represented.db.get_live_session("native-1") == before
    assert represented.cache._refresh.task is None


@pytest.mark.parametrize("qualified_peer", [False, True])
def test_fully_scoped_registration_without_cached_owner_keeps_legacy_resolution(
    represented: SimpleNamespace, qualified_peer: bool,
) -> None:
    represented.cache._cache.clear()
    represented.db.execute_write(
        "UPDATE live_sessions SET machine=?, repo=?, worktree_id=? WHERE session_id=?",
        ("host-a", "member/repository", "workspace", "native-1"),
    )
    response = represented.client.get(
        "/api/v1/live-sessions/resolve",
        params={
            "handle": "live:host-a:member/repository:workspace",
            "qualified_peer": str(qualified_peer).lower(),
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["session_id"] == "native-1"
    assert response.json()["repo"] == "member/repository"
    assert represented.cache._refresh.task is None


@pytest.mark.parametrize("qualified_peer", [False, True])
def test_unread_on_demand_owner_source_is_explicit_for_peer_addresses(
    represented: SimpleNamespace, qualified_peer: bool,
) -> None:
    represented.cache._cache.clear()
    response = represented.client.get(
        "/api/v1/live-sessions/resolve",
        params={
            "handle": "live:host-a:demo:workspace",
            "qualified_peer": str(qualified_peer).lower(),
        },
    )
    assert response.status_code == 503, response.text
    assert response.json()["detail"] == "owner_source_unavailable"
    assert represented.cache._refresh.task is None
    assert represented.client.get(
        "/api/v1/live-sessions/resolve", params={"handle": "workspace"},
    ).status_code == 404


def test_read_empty_owner_source_keeps_peer_address_absence(represented: SimpleNamespace) -> None:
    represented.cache._cache.clear()
    represented.cache._refresh.initialized = True
    response = represented.client.get(
        "/api/v1/live-sessions/resolve",
        params={"handle": "live:host-a:demo:workspace", "qualified_peer": "true"},
    )
    assert response.status_code == 404, response.text
    assert represented.cache._refresh.task is None


@pytest.mark.parametrize("change", ["native", "machine", "project", "worktree", "cwd", "ambiguous"])
def test_conflicting_or_unbound_owner_never_grants_scoped_observation(represented: SimpleNamespace, change: str) -> None:
    entry = represented.cache._cache["inventory:demo"][0]
    if change == "native":
        entry.last_session_id = "another-native"
    elif change == "machine":
        entry.machine = "host-b"
    elif change == "project":
        represented.app.state.resolver.inventory_sources["inventory:demo"].project = "other"
    elif change == "worktree":
        entry.id = "other"
    elif change == "cwd":
        entry.path = "/other"
    else:
        represented.cache._cache["inventory:demo"].append(
            WorktreeEntry(
                "other", "inventory:demo", "host-a", "/fixture", "dev", "active",
                last_session_id="native-1",
            ),
        )
    response = represented.client.get(
        "/api/v1/session-observations/native-1",
        params={"contract_version": "1", "project": "demo", "worktree_id": "workspace"},
    )
    assert '"code":"selection-mismatch"' in response.text, response.text
    assert '"kind":"snapshot"' not in response.text


@pytest.mark.parametrize("status", ["stale", "wedged", "expired"])
def test_owner_identity_does_not_make_an_unavailable_registration_sendable(represented: SimpleNamespace, status: str) -> None:
    if status == "stale":
        represented.db.execute_write(
            "UPDATE live_sessions SET updated_at=? WHERE session_id=?", (1.0, "native-1"),
        )
    else:
        represented.db.execute_write(
            "UPDATE live_sessions SET status=? WHERE session_id=?", (status, "native-1"),
        )
    response = represented.client.get(
        "/api/v1/live-sessions/resolve",
        params={"handle": "live:host-a:demo:workspace", "qualified_peer": "true"},
    )
    assert response.status_code == 404, response.text


def test_existing_unqualified_observation_keeps_its_stored_binding(represented: SimpleNamespace) -> None:
    represented.db.execute_write(
        "UPDATE live_sessions SET worktree_id=? WHERE session_id=?", ("workspace", "native-1"),
    )
    response = represented.client.get(
        "/api/v1/session-observations/native-1",
        params={"contract_version": "1", "worktree_id": "workspace"},
    )
    assert '"kind":"snapshot"' in response.text, response.text
    assert '"project":null' in response.text


def test_cached_scope_does_not_qualify_an_asserted_canonical_head(represented: SimpleNamespace) -> None:
    response = represented.client.get(
        "/api/v1/session-observations/native-1",
        params={
            "contract_version": "1", "project": "demo", "worktree_id": "workspace",
            "head_session_id": "native-1",
        },
    )
    assert '"code":"head-unavailable"' in response.text, response.text


def test_head_change_resolves_successor_without_retargeting_old_observation(represented: SimpleNamespace) -> None:
    represented.cache._cache["inventory:demo"][0].last_session_id = "native-2"
    represented.db.register_live_session(
        "native-2", machine=None, cwd="/fixture", worktree_id=None, repo=None,
        branch=None, pid=None, role=None, now=time.time(),
    )
    response = represented.client.get(
        "/api/v1/live-sessions/resolve", params={"handle": "workspace"},
    )
    assert response.status_code == 200 and response.json()["session_id"] == "native-2"
    response = represented.client.get(
        "/api/v1/session-observations/native-1",
        params={"contract_version": "1", "project": "demo", "worktree_id": "workspace"},
    )
    assert '"code":"selection-mismatch"' in response.text
    assert represented.db.get_live_session("native-1")["worktree_id"] is None


def test_competing_owned_native_identity_blocks_represented_handle(represented: SimpleNamespace) -> None:
    manager = represented.app.state.session_manager
    owned = Session(
        "managed-1", "fixture", SpawnTarget(
            type="local", cwd="/fixture", project="demo", worktree_id="workspace",
        ),
    )
    owned.acp_session_id = "other-native"
    owned.status = SessionStatus.IDLE
    manager._sessions[owned.session_id] = owned
    response = represented.client.get(
        "/api/v1/live-sessions/resolve", params={"handle": "workspace"},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "ambiguous_bridge_selector"
    assert represented.db.list_pending_live_messages("native-1") == []


@pytest.mark.parametrize("conflict", ["native", "workspace"])
def test_selector_does_not_remove_competing_cached_owners(
    represented: SimpleNamespace, conflict: str,
) -> None:
    represented.cache._cache["inventory:demo"].append(WorktreeEntry(
        "other" if conflict == "native" else "workspace",
        "inventory:demo", "host-a", "/fixture", "dev", "active",
        last_session_id="native-1" if conflict == "native" else "native-2",
    ))
    if conflict == "native":
        response = represented.client.get(
            "/api/v1/live-sessions/resolve", params={"handle": "workspace"},
        )
        assert response.status_code == 404, response.text
    response = represented.client.get(
        "/api/v1/session-observations/native-1",
        params={"contract_version": "1", "project": "demo", "worktree_id": "workspace"},
    )
    assert '"code":"selection-mismatch"' in response.text, response.text
    assert '"kind":"snapshot"' not in response.text


@pytest.mark.parametrize("cached_machine,registered_machine", [
    ("host-a", "HOST-A"), ("HOST-A", "host-a"), ("HOST-A", "HOST-A"),
])
def test_case_equivalent_local_machines_join_before_selection(
    represented: SimpleNamespace, cached_machine: str, registered_machine: str,
) -> None:
    represented.cache._cache["inventory:demo"][0].machine = cached_machine
    represented.db.execute_write(
        "UPDATE live_sessions SET machine=? WHERE session_id=?",
        (registered_machine, "native-1"),
    )
    before = represented.db.get_live_session("native-1")
    response = represented.client.get(
        "/api/v1/live-sessions/resolve",
        params={"handle": "live:HOST-A:DEMO:workspace", "qualified_peer": "true"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["session_id"] == "native-1"
    response = represented.client.get(
        "/api/v1/session-observations/native-1",
        params={"contract_version": "1", "project": "demo", "worktree_id": "workspace"},
    )
    assert '"kind":"snapshot"' in response.text, response.text
    assert represented.db.get_live_session("native-1") == before
    assert represented.cache._cache["inventory:demo"][0].machine == cached_machine


@pytest.mark.parametrize("roster_size", [0, 250])
def test_repeated_scope_checks_project_selected_identity_not_full_roster(
    represented: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, roster_size: int,
    record_property: Callable[[str, object], None],
) -> None:
    from agent_bridge import represented_scope
    from agent_bridge.bridge_inventory import project_bridges

    manager = represented.app.state.session_manager
    for index in range(roster_size):
        workspace, native = f"other-{index}", f"other-native-{index}"
        represented.cache._cache["inventory:demo"].append(WorktreeEntry(
            workspace, "inventory:demo", "host-a", f"/{workspace}", "dev", "active",
            last_session_id=native,
        ))
        managed = Session(workspace, "fixture", SpawnTarget(
            type="local", cwd=f"/{workspace}", project="demo", worktree_id=workspace,
        ))
        managed.acp_session_id = native
        manager._sessions[workspace] = managed
        represented.db.register_live_session(
            native, machine="host-a", cwd=f"/{workspace}", worktree_id=workspace,
            repo="demo", branch=None, pid=None, role=None, now=time.time(),
        )

    project = project_bridges
    list_live: Callable[..., list[dict[str, Any]]] = represented.db.list_live_sessions
    projected: list[int] = []
    queried: list[str] = []

    def selected_project(
        targets: list[dict[str, Any]], sources: dict[str, Any],
    ) -> dict[str, Any]:
        projected.append(len(targets))
        return project(targets, sources)

    def selected_registrations(
        worktree_id: str | None = None, *, include_dead: bool = False,
    ) -> list[dict[str, Any]]:
        assert worktree_id == "workspace"
        queried.append(worktree_id)
        return list_live(worktree_id, include_dead=include_dead)

    def no_managed_serialization(*args: Any, **kwargs: Any) -> None:
        pytest.fail("scope admission must not serialize managed sessions or read their DB rows")

    monkeypatch.setattr(represented_scope, "project_bridges", selected_project)
    monkeypatch.setattr(represented.db, "list_live_sessions", selected_registrations)
    monkeypatch.setattr(represented.db, "get_session", no_managed_serialization)
    row = represented.db.get_live_session("native-1")
    wall_ns: list[int] = []
    cpu_ns: list[int] = []
    for _ in range(10):
        wall, cpu = time.perf_counter_ns(), time.process_time_ns()
        scoped = represented_scope.registration_scope(represented.app.state, row)
        cpu_ns.append(time.process_time_ns() - cpu)
        wall_ns.append(time.perf_counter_ns() - wall)
        assert scoped["worktree_id"] == "workspace"
    assert projected == [2] * 10
    assert queried == ["workspace"] * 10
    record_property("represented_scope_admission_performance", json.dumps({
        "unrelated_workspaces": roster_size, "unrelated_managed_sessions": roster_size,
        "boundary": "synchronous represented scope admission; fixture-owned SQLite",
        "wall_ns": wall_ns, "cpu_ns": cpu_ns, "projection_inputs": projected,
        "scoped_registration_queries": len(queried),
        "includes_fixture_preparation": False, "not_installed_service": True,
    }, sort_keys=True))


@pytest.mark.parametrize("change", ["owner", "registration", "managed", "configuration"])
def test_scope_rechecks_actual_owner_inputs_without_refresh_generation(
    represented: SimpleNamespace, change: str,
) -> None:
    response = represented.client.get(
        "/api/v1/live-sessions/resolve", params={"handle": "workspace"},
    )
    assert response.status_code == 200
    metadata = represented.cache._refresh.metadata()
    if change == "owner":
        represented.cache._cache["inventory:demo"] = [WorktreeEntry(
            "workspace", "inventory:demo", "host-a", "/fixture", "dev", "active",
            last_session_id="native-2",
        )]
        represented.db.register_live_session(
            "native-2", machine=None, cwd="/fixture", worktree_id=None, repo=None,
            branch=None, pid=None, role=None, now=time.time(),
        )
    elif change == "registration":
        represented.db.register_live_session(
            "native-2", machine="host-a", cwd="/fixture", worktree_id="workspace",
            repo="demo", branch=None, pid=None, role=None, now=time.time(),
        )
    elif change == "managed":
        owned = Session("managed-2", "fixture", SpawnTarget(
            type="local", cwd="/fixture", project="demo", worktree_id="workspace",
        ))
        owned.acp_session_id = "native-2"
        owned.status = SessionStatus.IDLE
        represented.app.state.session_manager._sessions[owned.session_id] = owned
    else:
        represented.app.state.resolver.inventory_sources["inventory:demo"].project = "other"
    response = represented.client.get(
        "/api/v1/live-sessions/resolve",
        params={"handle": "live:host-a:demo:workspace", "qualified_peer": "true"},
    )
    if change == "owner":
        assert response.status_code == 200 and response.json()["session_id"] == "native-2"
    elif change == "configuration":
        assert response.status_code == 404, response.text
    else:
        assert response.status_code == 409, response.text
    assert represented.cache._refresh.metadata() == metadata
    assert represented.cache._refresh.task is None
