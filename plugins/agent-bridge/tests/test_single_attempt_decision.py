"""The versioned single-attempt entry point must not replay inference."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.decision_client import DecisionRpcError, PersistentDecisionClient
from agent_bridge.decision_config import DecisionRouterConfig
from agent_bridge.routes.decisions import router


@pytest.mark.parametrize(("kind", "status"), [
    ("timeout", 503), ("unavailable", 503), ("rateLimited", 429),
])
def test_single_attempt_http_never_retries_or_falls_back(
    monkeypatch: pytest.MonkeyPatch, kind: str, status: int,
) -> None:
    app = FastAPI()
    app.include_router(router)
    decision = PersistentDecisionClient(DecisionRouterConfig(
        max_retries=2, fallback_model="other-model",
    ))
    app.state.decision_client = decision
    calls: list[str] = []

    async def refuse(method: str, params: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
        assert method == "decisions.ask" and timeout_s <= 2.5
        calls.append(params["model"])
        raise DecisionRpcError("fixture failure", kind=kind)

    monkeypatch.setattr(decision, "_send_once_locked", refuse)
    with TestClient(app) as client:
        response = client.post("/api/v1/decisions/ask-once", json={
            "context": {"kind": "json", "value": {}},
            "questions": [{"name": "ready", "kind": "boolean"}],
            "timeout_ms": 250,
        })
    assert response.status_code == status
    assert response.json()["detail"]["kind"] == kind
    assert len(calls) == 1
