"""Versioned hosted reads across actual client and ASGI serialization."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_index.client import AgentIndexClient
from agent_index.hosted_query_contract import hosted_query_contract
from agent_index.server import build_app


@dataclass
class Backend:
    read_count: Callable[[], int]
    calls: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    reads: list[int] = field(default_factory=list)

    def search(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        return self._result("search", query, kwargs)

    def find_similar(self, chunk_id: str, **kwargs: Any) -> list[dict[str, Any]]:
        return self._result("similar", chunk_id, kwargs)

    def _result(
        self,
        operation: str,
        term: str,
        filters: dict[str, Any],
    ) -> list[dict[str, Any]]:
        self.calls.append((operation, term, filters))
        self.reads.append(self.read_count())
        return [
            {
                "chunk_id": "selected",
                "score": 0.75,
                "file_path": "docs/one.md",
                "source": "git:repo",
                "language": "markdown",
                "chunk_type": "text",
                "content": "selected content",
                "line_start": 1,
                "line_end": 2,
                "metadata": {"labels": ["triage,ready", "owner's-note"], "state": "open"},
            }
        ]


@dataclass
class Wire:
    api: AgentIndexClient
    app: FastAPI
    http: TestClient
    backend: Backend
    requests: list[httpx.Request]


def _client_transport(
    monkeypatch: pytest.MonkeyPatch,
    handle: Callable[[httpx.Request], httpx.Response],
) -> list[httpx.Request]:
    requests: list[httpx.Request] = []
    real_client = httpx.Client

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handle(request)

    def client(**kwargs: Any) -> httpx.Client:
        return real_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    return requests


@pytest.fixture()
def wire(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Wire:
    from agent_index.search import engine as search_engine

    monkeypatch.setenv("AGENT_INDEX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGENT_INDEX_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_INDEX_INSTALLATION_ID", "example/agent-index")
    app = build_app()
    backend = Backend(lambda: app.state.drain_gate.reads)
    monkeypatch.setattr(search_engine, "create_search_engine", lambda: backend)
    http = TestClient(app)

    def forward(request: httpx.Request) -> httpx.Response:
        response = http.request(
            request.method,
            request.url.raw_path.decode(),
            content=request.content,
            headers=request.headers,
        )
        return httpx.Response(
            response.status_code,
            content=response.content,
            headers=response.headers,
        )

    requests = _client_transport(monkeypatch, forward)
    return Wire(
        AgentIndexClient("http://receiver", installation_id="example/agent-index"),
        app,
        http,
        backend,
        requests,
    )


def test_baseline_reads_retain_get_shape_without_a_handshake(wire: Wire) -> None:
    search = wire.api.search("needle", limit=3, source="git:repo", language=None, repo=None)
    similar = wire.api.similar("seed", limit=2, source=None)
    assert [(r.method, r.url.path) for r in wire.requests] == [
        ("GET", "/search"),
        ("GET", "/similar"),
    ]
    assert wire.backend.calls == [
        (
            "search",
            "needle",
            {
                "limit": 3,
                "source": "git:repo",
                "language": None,
                "repo": None,
            },
        ),
        ("similar", "seed", {"limit": 2, "source": None}),
    ]
    assert wire.backend.reads == [1, 1]
    assert "query_contract_version" not in search and "query_contract_version" not in similar
    assert "metadata" not in search["hits"][0] and "metadata" not in similar["hits"][0]


@pytest.mark.parametrize("operation", ["search", "similar"])
def test_rich_reads_preserve_json_selectors_and_metadata(wire: Wire, operation: str) -> None:
    wire.api.read_headers = {"X-Test-Read": "synthetic"}
    filters: dict[str, Any] = {
        "limit": 3,
        "source": "git:repo",
        "language": "markdown",
        "repo": "owner/repo",
        "file_path_glob": "docs/[ab]*'quoted?.md",
        "labels": ["triage,ready", "owner's-note"],
        "camera": ["north", "door"],
        "voice": ["narrator", "editor"],
    }
    if operation == "search":
        result = wire.api.search(
            "needle",
            **filters,
            model="prose",
            include_metadata=True,
        )
        expected = {**filters, "model": "prose"}
    else:
        result = wire.api.similar(
            "needle",
            **filters,
            min_score=0.25,
            include_metadata=True,
        )
        expected = {**filters, "min_score": 0.25}
    assert [(r.method, r.url.path) for r in wire.requests] == [
        ("GET", "/health"),
        ("POST", f"/{operation}"),
    ]
    assert all(request.headers["X-Test-Read"] == "synthetic" for request in wire.requests)
    body = json.loads(wire.requests[1].content)
    assert body["labels"] == filters["labels"] and body["voice"] == filters["voice"]
    assert body["file_path_glob"] == filters["file_path_glob"]
    assert wire.backend.calls == [(operation, "needle", expected)]
    assert wire.backend.reads == [1] and wire.app.state.drain_gate.reads == 0
    assert result["query_contract_version"] == 1
    assert result["hits"][0]["metadata"] == {
        "labels": filters["labels"],
        "state": "open",
    }
    with pytest.raises(RuntimeError, match="cannot perform lifecycle"):
        wire.api.reindex()
    with pytest.raises(RuntimeError, match="cannot perform lifecycle"):
        wire.api.shutdown()
    assert len(wire.requests) == 2


@pytest.mark.parametrize("version", [True, "1", 1.0, 2, None])
def test_invalid_request_version_refuses_before_engine_creation(
    wire: Wire,
    version: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agent_index.search.engine.create_search_engine",
        lambda: pytest.fail("invalid request must not create a query engine"),
    )
    result = wire.http.post(
        "/search",
        json={
            "query_contract_version": version,
            "query": "needle",
        },
    )
    assert result.status_code == 422 and wire.backend.calls == []


def test_unknown_request_field_refuses_and_optional_metadata_stays_optional(
    wire: Wire,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(
            "agent_index.search.engine.create_search_engine",
            lambda: pytest.fail("invalid request must not create a query engine"),
        )
        refused = wire.http.post(
            "/similar",
            json={
                "query_contract_version": 1,
                "chunk_id": "seed",
                "unsupported_filter": "value",
            },
        )
    assert refused.status_code == 422 and wire.backend.calls == []
    accepted = wire.http.post(
        "/similar",
        json={
            "query_contract_version": 1,
            "chunk_id": "seed",
            "file_path_glob": "*.md",
        },
    )
    assert accepted.status_code == 200 and accepted.json()["available"] is True
    assert "metadata" not in accepted.json()["hits"][0]


@pytest.mark.parametrize("state", ["passive", "draining"])
@pytest.mark.parametrize("operation", ["search", "similar"])
def test_versioned_reads_share_existing_admission(
    wire: Wire,
    state: str,
    operation: str,
) -> None:
    if state == "passive":
        wire.app.state.promoted = False
    else:
        wire.app.state.drain_gate.set_draining(True)
    result = wire.http.post(
        f"/{operation}",
        json={
            "query_contract_version": 1,
            "query" if operation == "search" else "chunk_id": "needle",
        },
    )
    assert result.status_code == 503
    assert result.headers["retry-after"] == "1"
    assert wire.backend.calls == [] and wire.app.state.drain_gate.reads == 0


@pytest.mark.parametrize(
    "contract",
    [
        None,
        {},
        {"schema": "other", "versions": [1]},
        {"schema": "agent-index.hosted-query", "versions": [True]},
        {"schema": "agent-index.hosted-query", "versions": ["1"]},
        {"schema": "agent-index.hosted-query", "versions": [2]},
    ],
)
def test_unsupported_peer_never_receives_an_unfiltered_query(
    monkeypatch: pytest.MonkeyPatch,
    contract: Any,
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/health"
        return httpx.Response(200, json={"query_contract": contract})

    requests = _client_transport(monkeypatch, handle)
    api = AgentIndexClient("http://receiver", installation_id="")
    with pytest.raises(RuntimeError, match="does not support hosted query v1"):
        api.search("needle", limit=2, source=None, language=None, repo=None, labels=["ready"])
    assert len(requests) == 1


def test_baseline_legacy_peer_and_rollback_method_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    calls: list[str] = []

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"query_contract": hosted_query_contract()}

    @app.get("/search")
    def legacy_search(q: str) -> dict[str, Any]:
        calls.append(q)
        return {"query": q, "available": True, "hits": []}

    http = TestClient(app)

    def forward(request: httpx.Request) -> httpx.Response:
        result = http.request(
            request.method,
            request.url.raw_path.decode(),
            content=request.content,
        )
        return httpx.Response(result.status_code, content=result.content)

    requests = _client_transport(monkeypatch, forward)
    api = AgentIndexClient("http://receiver", installation_id="")
    assert api.search("baseline", limit=2, source=None, language=None, repo=None)["available"]
    assert calls == ["baseline"]
    calls.clear()
    requests.clear()
    with pytest.raises(httpx.HTTPStatusError) as error:
        api.search("required", limit=2, source=None, language=None, repo=None, model="prose")
    assert error.value.response.status_code == 405
    assert calls == []
    assert [(r.method, r.url.path) for r in requests] == [
        ("GET", "/health"),
        ("POST", "/search"),
    ]


@pytest.mark.parametrize(
    "reply",
    [
        {"available": True, "hits": []},
        {"query_contract_version": True, "available": True, "hits": []},
        {
            "query_contract_version": 1,
            "available": True,
            "hits": [{"chunk_id": "missing-metadata"}],
        },
        {"query_contract_version": 1, "available": False, "hits": []},
    ],
)
def test_malformed_reply_does_not_become_success_or_trigger_a_fallback(
    monkeypatch: pytest.MonkeyPatch,
    reply: dict[str, Any],
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=(
                {"query_contract": hosted_query_contract()}
                if request.url.path == "/health"
                else reply
            ),
        )

    requests = _client_transport(monkeypatch, handle)
    api = AgentIndexClient("http://receiver", installation_id="")
    with pytest.raises(RuntimeError, match="invalid hosted query v1 response"):
        api.similar("seed", limit=2, source=None, include_metadata=True)
    assert len(requests) == 2 and requests[-1].method == "POST"


def test_backend_unavailability_remains_a_truthful_versioned_read(
    wire: Wire,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable() -> Any:
        raise RuntimeError("fixture query backend unavailable")

    from agent_index.search import engine as search_engine

    monkeypatch.setattr(search_engine, "create_search_engine", unavailable)
    result = wire.api.search(
        "needle",
        limit=2,
        source=None,
        language=None,
        repo=None,
        include_metadata=True,
    )
    assert result["available"] is False and result["hits"] == []
    assert "fixture query backend unavailable" in result["error"]
    assert result["query_contract_version"] == 1
