"""Route-level regression test ensuring unauthenticated /health strips sensitive federation fields."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.routes import health as health_route


class _StubSpoke:
    def status_summary(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "spoke_id": "private-spoke-id",
            "epoch": "ep-private-1234",
            "endpoint": "wss://svc:super-secret-pass@gateway.internal/federation",
            "connected": True,
            "transport": "ws",
            "hub_id": "private-hub-id",
            "hub_epoch": "hub-ep-9999",
            "bridge_inventory_snapshots": True,
            "fleet_bridge_reflection": {
                "enabled": True,
                "negotiated": True,
                "state": "ready",
                "last_error": "helper-stderr-secret-token-xyz",
            },
            "last_error": "credential-helper failed: raw-secret-value-abc",
        }


def test_unauthenticated_health_redacts_sensitive_federation_diagnostics() -> None:
    app = FastAPI()
    app.state.ready = True
    app.state.federation_spoke = _StubSpoke()
    app.include_router(health_route.router)

    with TestClient(app) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["federation"] == {
        "enabled": True,
        "connected": True,
        "bridge_inventory_snapshots": True,
        "fleet_bridge_reflection": {
            "enabled": True,
            "negotiated": True,
            "state": "ready",
        },
    }
    raw_text = resp.text
    for leaked in (
        "super-secret-pass",
        "gateway.internal",
        "raw-secret-value-abc",
        "helper-stderr-secret-token-xyz",
        "private-spoke-id",
        "private-hub-id",
        "endpoint",
        "last_error",
    ):
        assert leaked not in raw_text
