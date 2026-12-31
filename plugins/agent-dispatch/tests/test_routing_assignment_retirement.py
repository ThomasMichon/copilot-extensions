"""Mixed-version coverage for the retired routing-assignment routes.

An older installed client still calls the routing-assignment routes. An upgraded
coordinator keeps answering them as deprecated no-ops until the declared sunset.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_dispatch.client import DispatchClient
from agent_dispatch.coordinator import create_app
from agent_dispatch.coordinator_routing_retired import (
    DEPRECATION_HEADER,
    RETIRED_CONTRACT,
    SUNSET_HEADER,
)
from tests._helpers import TEST_REPO
from tests._helpers import RepoDefaultingQueue as TaskQueue

# The routing tables an earlier coordinator created. Upgraded databases keep them.
_PRIOR_ROUTING_DDL = (
    "CREATE TABLE IF NOT EXISTS routing_assignments ("
    " schema_version INTEGER NOT NULL, assignment_id TEXT PRIMARY KEY,"
    " task_id TEXT NOT NULL, attempt INTEGER NOT NULL, parent_assignment_id TEXT,"
    " purpose TEXT NOT NULL, selected_model TEXT NOT NULL, eligibility_state TEXT NOT NULL,"
    " selection_reason TEXT NOT NULL, execution_surface TEXT NOT NULL,"
    " containment_profile_ref TEXT, trial_ref TEXT, decision_ref TEXT NOT NULL,"
    " coordinator_session_ref TEXT, worker_session_ref TEXT, state TEXT NOT NULL,"
    " terminal_disposition TEXT, reason_code TEXT, created_at REAL NOT NULL,"
    " updated_at REAL NOT NULL, UNIQUE(task_id, attempt))",
    "CREATE TABLE IF NOT EXISTS routing_assignment_events ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,"
    " assignment_id TEXT NOT NULL, event_type TEXT NOT NULL, occurred_at REAL NOT NULL,"
    " from_state TEXT, to_state TEXT NOT NULL, actor_role TEXT NOT NULL, reason_code TEXT,"
    " worker_session_ref TEXT, provider TEXT, provider_billing_event_ref TEXT)",
)

_ASSIGNMENT = {
    "purpose": "implementation",
    "selected_model": "example-model",
    "eligibility_state": "demonstrated",
    "selection_reason": "fixture",
    "execution_surface": "cli",
    "decision_ref": "decision-1",
}


class _PriorReleaseClient(DispatchClient):
    """The routing-assignment calls an earlier DispatchClient release made."""

    def record_routing_assignment(self, key: str, assignment: dict[str, Any]) -> dict[str, Any]:
        return cast(dict[str, Any], self._unwrap(
            self._http.post(f"/spawn-reservations/{key}/routing-assignment", json=assignment)
        ))

    def transition_routing_assignment(self, assignment_id: str, *, event_type: str, actor_role: str) -> dict[str, Any]:
        return cast(dict[str, Any], self._unwrap(self._http.post(
            f"/routing-assignments/{assignment_id}/transition",
            json={
                "event_type": event_type, "actor_role": actor_role, "terminal_disposition": None,
                "reason_code": None, "worker_session_ref": None,
            },
        )))

    def record_routing_billing_ref(
        self, assignment_id: str, *, event_id: str, provider: str,
        provider_billing_event_ref: str, actor_role: str,
    ) -> dict[str, Any]:
        return cast(dict[str, Any], self._unwrap(self._http.post(
            f"/routing-assignments/{assignment_id}/billing-ref",
            json={
                "event_id": event_id, "provider": provider,
                "provider_billing_event_ref": provider_billing_event_ref,
                "actor_role": actor_role, "occurred_at": None,
            },
        )))

    def routing_assignment(self, assignment_id: str) -> dict[str, Any]:
        return cast(dict[str, Any], self._unwrap(self._http.get(f"/routing-assignments/{assignment_id}")))

    def routing_assignments(self, *, task_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit}
        if task_id is not None:
            params["task_id"] = task_id
        return cast(list[dict[str, Any]], self._unwrap(self._http.get("/routing-assignments", params=params)))

    def routing_assignment_events(self, assignment_id: str) -> list[dict[str, Any]]:
        return cast(list[dict[str, Any]], self._unwrap(
            self._http.get(f"/routing-assignments/{assignment_id}/events")
        ))


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "tasks.db"


@pytest.fixture
def app(db_path: Path) -> FastAPI:
    return create_app(TaskQueue(db_path), enable_mcp=False)


@pytest.fixture
def api(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as client:
        yield client


@pytest.fixture
def prior_client(api: TestClient) -> Iterator[_PriorReleaseClient]:
    def forward(request: httpx.Request) -> httpx.Response:
        response = api.request(
            request.method, request.url.raw_path.decode(),
            content=request.content, headers=dict(request.headers),
        )
        return httpx.Response(response.status_code, content=response.content, headers=dict(response.headers))

    client = _PriorReleaseClient("http://isolated", transport=httpx.MockTransport(forward))
    with client:
        yield client


def _reservation_key(db_path: Path) -> tuple[str, str]:
    queue = TaskQueue(db_path)
    task = queue.create("routing fixture", repo=TEST_REPO)
    reservation, _ = queue.reserve_spawn(task.id)
    return task.id, reservation.key


def _routing_rows(db_path: Path) -> tuple[int, int]:
    with sqlite3.connect(db_path) as conn:
        assignments = conn.execute("SELECT COUNT(*) FROM routing_assignments").fetchone()[0]
        events = conn.execute("SELECT COUNT(*) FROM routing_assignment_events").fetchone()[0]
    return int(assignments), int(events)


def test_prior_client_routing_calls_are_deprecated_no_ops(
    app: FastAPI, db_path: Path, prior_client: _PriorReleaseClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(app.state.bus, "publish", published.append)
    task_id, key = _reservation_key(db_path)

    recorded = prior_client.record_routing_assignment(key, _ASSIGNMENT)
    changed = prior_client.transition_routing_assignment(key, event_type="started", actor_role="supervisor")
    billed = prior_client.record_routing_billing_ref(
        key, event_id="event-1", provider="example", provider_billing_event_ref="ref-1", actor_role="supervisor",
    )

    assert (recorded["created"], recorded["assignment"], recorded["retired"]) == (False, None, True)
    assert (changed["changed"], changed["assignment"], changed["retired"]) == (False, None, True)
    assert (billed["created"], billed["assignment_id"], billed["retired"]) == (False, key, True)
    assert recorded["deprecation"]["contract"] == RETIRED_CONTRACT
    assert prior_client.routing_assignments(task_id=task_id) == []
    assert prior_client.routing_assignment_events(key) == []
    assert prior_client.routing_assignment(key)["retired"] is True
    assert published == []
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'routing_assignment%'"
        ).fetchall() == []


def test_retired_routes_send_deprecation_and_sunset_headers(api: TestClient) -> None:
    responses = [
        api.post("/spawn-reservations/missing/routing-assignment", json=_ASSIGNMENT),
        api.post("/routing-assignments/a/transition", json={"event_type": "started", "actor_role": "r"}),
        api.post("/routing-assignments/a/billing-ref", json={
            "event_id": "e", "provider": "p", "provider_billing_event_ref": "b", "actor_role": "r",
        }),
        api.get("/routing-assignments", params={"task_id": "t", "limit": 5}),
        api.get("/routing-assignments/a/events"),
        api.get("/routing-assignments/a"),
    ]

    for response in responses:
        assert response.status_code == 200, response.text
        assert response.headers["Deprecation"] == DEPRECATION_HEADER
        assert response.headers["Sunset"] == SUNSET_HEADER


def test_retired_routes_still_reject_unknown_and_missing_fields(api: TestClient) -> None:
    unknown = api.post("/spawn-reservations/k/routing-assignment", json={**_ASSIGNMENT, "typo": "x"})
    missing = api.post("/routing-assignments/a/transition", json={"event_type": "started"})

    assert (unknown.status_code, missing.status_code) == (422, 422)


def test_upgraded_database_keeps_prior_routing_rows_for_rollback(db_path: Path) -> None:
    task_id, key = _reservation_key(db_path)
    with sqlite3.connect(db_path) as conn:
        for statement in _PRIOR_ROUTING_DDL:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO routing_assignments VALUES (1, ?, ?, 1, NULL, 'p', 'm', 'demonstrated',"
            " 'r', 'cli', NULL, NULL, 'd', NULL, NULL, 'assigned', NULL, NULL, 1.0, 1.0)",
            (key, task_id),
        )
        conn.execute(
            "INSERT INTO routing_assignment_events (event_id, assignment_id, event_type, occurred_at,"
            " to_state, actor_role) VALUES ('e1', ?, 'assigned', 1.0, 'assigned', 'supervisor')",
            (key,),
        )

    with TestClient(create_app(TaskQueue(db_path), enable_mcp=False)) as api:
        assert api.post(f"/spawn-reservations/{key}/routing-assignment", json=_ASSIGNMENT).status_code == 200
        assert api.post(f"/routing-assignments/{key}/transition",
                        json={"event_type": "completed", "actor_role": "supervisor"}).status_code == 200

    assert _routing_rows(db_path) == (1, 1)
