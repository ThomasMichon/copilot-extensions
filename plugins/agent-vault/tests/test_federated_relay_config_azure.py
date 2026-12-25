"""Strictly typed tests for Azure grant loading and forwarding in agent-vault federated relay."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from agent_vault.federated_relay import RelayRuntime
from agent_vault.federated_relay_config import load

RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"
TENANT = "72f988bf-86f1-41af-91ab-2d7cd011db47"


def _base_selection(root: Path, grants: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema": "agent-vault.federated-relay",
        "version": 1,
        "mode": "federated-relay",
        "fleet": "fleet-a",
        "gateway": "gateway-a",
        "slot": "service-a",
        "installation": "vault-test",
        "service": "vault-available-v1",
        "prefix": "/api",
        "gateway_origin": "https://gateway.invalid",
        "conduit_file": str(root / "conduit.json"),
        "gateway_ca": None,
        "proof_key_file": str(root / "proof.pem"),
        "account_policy_file": str(root / "policy.json"),
        "grants": grants,
        "auth": {"kind": "machine", "principal": "service-a", "audience": "gateway"},
    }


def _azure_grant(**overrides: Any) -> dict[str, Any]:
    grant: dict[str, Any] = {
        "principal": "caller-a",
        "source": "ado-local",
        "account": "operator@contoso.invalid",
        "recipient": "consumer-a",
        "host": "dev.azure.com",
        "action": "get-azure-token",
        "resource": RESOURCE,
        "tenant": TENANT,
    }
    grant.update(overrides)
    return grant


def _github_grant(**overrides: Any) -> dict[str, Any]:
    grant: dict[str, Any] = {
        "principal": "caller-a",
        "source": "gh-local",
        "account": "octocat",
        "recipient": "consumer-a",
        "host": "github.com",
        "action": "get-github-token",
    }
    grant.update(overrides)
    return grant


def test_azure_grant_preserves_resource_and_tenant_alongside_github_grant(tmp_path: Path) -> None:
    expected = _base_selection(tmp_path, [_github_grant(), _azure_grant()])
    (tmp_path / "federated-relay.json").write_text(json.dumps(expected), encoding="utf-8")
    loaded = load(tmp_path)
    assert loaded == expected
    assert loaded is not None
    assert loaded["grants"][1]["resource"] == RESOURCE
    assert loaded["grants"][1]["tenant"] == TENANT


@pytest.mark.parametrize("bad_grant", [
    {k: v for k, v in _azure_grant().items() if k != "resource"},
    {k: v for k, v in _azure_grant().items() if k != "tenant"},
    _azure_grant(resource="*"),
    _azure_grant(tenant="*"),
    _azure_grant(action="get-custom-token"),
    _github_grant(resource=RESOURCE, tenant=TENANT),
    _github_grant(resource=RESOURCE),
    _github_grant(action="unknown-action"),
])
def test_invalid_azure_and_github_grants_fail_closed(
    tmp_path: Path, bad_grant: dict[str, Any],
) -> None:
    payload = _base_selection(tmp_path, [bad_grant])
    (tmp_path / "federated-relay.json").write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="relay-grants-invalid"):
        load(tmp_path)


def test_relay_runtime_forwards_azure_and_github_grants_to_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    gas: Any = importlib.import_module("fleet_manager.gateway_account_source")

    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    (tmp_path / "proof.pem").write_bytes(pem)
    (tmp_path / "policy.json").write_text("{}", encoding="utf-8")
    (tmp_path / "conduit.json").write_text("{}", encoding="utf-8")
    payload = _base_selection(tmp_path, [_github_grant(), _azure_grant()])
    (tmp_path / "federated-relay.json").write_text(json.dumps(payload), encoding="utf-8")

    captured: list[tuple[Any, ...]] = []
    real_handler = gas.AccountSourceHandler

    def spy_handler(*args: Any, **kwargs: Any) -> Any:
        captured.append(kwargs["grants"])
        return real_handler(*args, **kwargs)

    monkeypatch.setattr(gas, "AccountSourceHandler", spy_handler)
    selected = load(tmp_path)
    assert selected is not None
    runtime = RelayRuntime(selected)
    assert runtime._handler is not None
    assert len(captured) == 1
    gh_grant, az_grant = captured[0]
    assert gh_grant.action == "get-github-token"
    assert gh_grant.resource is None and gh_grant.tenant is None
    assert az_grant.action == "get-azure-token"
    assert az_grant.resource == RESOURCE and az_grant.tenant == TENANT
