"""Unit tests for native fleet-manager vault-token-fetch CLI and protocol."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from collections.abc import Mapping
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fleet_manager.__main__ import main
from fleet_manager.gateway_vault_available import NORMAL_FETCH_CONTRACT
from fleet_manager.machine_identity import PROFILE as MACHINE_PROFILE
from fleet_manager.machine_identity import (
    MachineBinding,
    MachineIdentityVerifier,
)
from fleet_manager.planning import PlanError, canonical
from fleet_manager.vault_token_fetch import (
    VaultTokenFetchRequest,
    fetch_vault_forge_credential,
    format_forge_credential_json,
)


def _write_p256_key(path: Path) -> tuple[bytes, dict[str, str]]:
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    path.write_bytes(pem)
    if hasattr(os, "chmod") and os.name != "nt":
        os.chmod(path, 0o600)
    nums = key.public_key().public_numbers()
    jwk = {
        "kty": "EC",
        "crv": "P-256",
        "x": base64.urlsafe_b64encode(nums.x.to_bytes(32, "big")).rstrip(b"=").decode("ascii"),
        "y": base64.urlsafe_b64encode(nums.y.to_bytes(32, "big")).rstrip(b"=").decode("ascii"),
    }
    return pem, jwk


def _write_cap(path: Path, value: str = "a" * 64) -> Path:
    path.write_text(value + "\n", encoding="ascii")
    if hasattr(os, "chmod") and os.name != "nt":
        os.chmod(path, 0o600)
    return path


def test_fetch_vault_forge_credential_verifies_real_machine_proof(tmp_path: Path) -> None:
    key_file = tmp_path / "proof.pem"
    _, pub_jwk = _write_p256_key(key_file)
    cap_file = _write_cap(tmp_path / "cap")
    origin = "https://fleet-gateway:8443"
    now = 1_766_100_000

    verifier = MachineIdentityVerifier(
        audience=origin,
        bindings=(
            MachineBinding(
                principal="fleet-pull-requests",
                kind="caller",
                resource="cloud2-vault",
                public_key=canonical(pub_jwk),
                expires_at=now + 3600,
            ),
        ),
        trust_valid_until=now + 3600,
        clock=lambda: now,
    )

    seen_requests: list[tuple[str, str]] = []

    def fake_exchange(
        orig: str,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> tuple[int, bytes]:
        seen_requests.append((method, path))
        assert orig == origin
        if method == "GET" and path == "/_fleet/machine-challenge":
            return 200, canonical({"nonce": verifier.nonce, "profile": MACHINE_PROFILE})
        assert method == "POST" and path == "/api/v1/vault/token-fetch"
        assert headers["Authorization"] == "Fleet-Machine fleet-pull-requests"
        assert headers["X-Agent-Index-Installation-Id"] == "cloud2-vault-unified-v1"
        verified = verifier.verify(
            "fleet-pull-requests",
            headers["Fleet-Machine-Proof"],
            method="POST",
            target_uri=origin + path,
            kind="caller",
            resource="cloud2-vault",
            content_digest=hashlib.sha256(body).hexdigest(),
        )
        assert verified.subject == "fleet-pull-requests"
        payload = json.loads(body.decode("utf-8"))
        assert payload["source"] == "copilot-extensions"
        assert payload["account"] == "ThomasMichon"
        assert payload["action"] == "get-github-token"
        assert payload["capability"] == "a" * 64
        return 200, canonical(
            {
                "source": "copilot-extensions",
                "account": "ThomasMichon",
                "recipient": "fleet-pull-requests",
                "host": "github.com",
                "action": "get-github-token",
                "fetch_contract": NORMAL_FETCH_CONTRACT,
                "installationId": "cloud2-vault-unified-v1",
                "acquisition": "normal-fetch",
                "token": "ghs_synthetic_test_token_12345",
                "token_expires_at": now + 600,
            }
        )

    cred = fetch_vault_forge_credential(
        VaultTokenFetchRequest(
            origin=origin,
            principal="fleet-pull-requests",
            resource="cloud2-vault",
            key_file=key_file,
            source="copilot-extensions",
            account="ThomasMichon",
            capability_file=cap_file,
            installation_id="cloud2-vault-unified-v1",
            repository="ThomasMichon/copilot-extensions",
        ),
        exchange=fake_exchange,
        now_fn=lambda: now,
    )
    assert seen_requests == [("GET", "/_fleet/machine-challenge"), ("POST", "/api/v1/vault/token-fetch")]
    assert cred["schema"] == "fleet-manager.forge-credential"
    assert cred["version"] == 1
    assert cred["token"] == "ghs_synthetic_test_token_12345"
    assert cred["expires_at"] == now + 600
    assert cred["forge"]["repository"] == "ThomasMichon/copilot-extensions"
    parsed = json.loads(format_forge_credential_json(cred))
    assert parsed == cred


def test_fetch_vault_forge_credential_azure_and_refusals(tmp_path: Path) -> None:
    key_file = tmp_path / "proof.pem"
    _write_p256_key(key_file)
    cap_file = _write_cap(tmp_path / "cap")
    now = 1_766_100_000
    nonce = "A" * 43

    def fake_ado_exchange(
        _orig: str,
        method: str,
        path: str,
        _headers: Mapping[str, str],
        body: bytes,
    ) -> tuple[int, bytes]:
        if method == "GET":
            return 200, canonical({"nonce": nonce, "profile": MACHINE_PROFILE})
        doc = json.loads(body.decode("utf-8"))
        assert doc["action"] == "get-azure-token"
        assert "resource" not in doc and "tenant" not in doc
        return 200, canonical(
            {
                "source": "ado-main",
                "account": "operator@example.com",
                "recipient": "fleet-pull-requests",
                "host": "dev.azure.com",
                "action": "get-azure-token",
                "fetch_contract": NORMAL_FETCH_CONTRACT,
                "installationId": "vault-1",
                "acquisition": "normal-fetch",
                "token": "ado_tok_value",
                "token_expires_at": now + 900,
                "resource": "499b84ac-1321-427f-aa17-267ca6975798",
                "tenant": "tenant-guid-1",
            }
        )

    cred = fetch_vault_forge_credential(
        VaultTokenFetchRequest(
            origin="https://fleet-gateway:8443",
            principal="fleet-pull-requests",
            resource="cloud2-vault",
            key_file=key_file,
            source="ado-main",
            account="operator@example.com",
            capability_file=cap_file,
            installation_id="vault-1",
            repository="myproj/myrepo",
            host="dev.azure.com",
            action="get-azure-token",
            provider="azure-devops",
            api_base="https://dev.azure.com/myorg",
            azure_resource="499b84ac-1321-427f-aa17-267ca6975798",
            azure_tenant="tenant-guid-1",
        ),
        exchange=fake_ado_exchange,
        now_fn=lambda: now,
    )
    assert cred["forge"]["provider"] == "azure-devops"
    assert cred["expires_at"] == now + 900

    # Non-loopback connect_host is refused
    with pytest.raises(PlanError, match="loopback"):
        fetch_vault_forge_credential(
            VaultTokenFetchRequest(
                origin="https://fleet-gateway:8443",
                principal="fleet-pull-requests",
                resource="cloud2-vault",
                key_file=key_file,
                source="s",
                account="a",
                capability_file=cap_file,
                installation_id="v1",
                repository="org/repo",
                connect_host="10.0.0.9",
            ),
            exchange=fake_ado_exchange,
        )

    # GatewayAccountFetch --binding mode sends {"fetch_contract", "binding", "sources"} and verifies binding response
    def fake_gw_binding_exchange(
        _orig: str, method: str, _path: str, _headers: Mapping[str, str], body: bytes
    ) -> tuple[int, bytes]:
        if method == "GET":
            return 200, canonical({"nonce": nonce, "profile": MACHINE_PROFILE})
        doc = json.loads(body.decode("utf-8"))
        assert set(doc) == {"fetch_contract", "binding", "sources"}
        assert doc["binding"] == "gh-observe"
        assert doc["sources"] == {"ctrl-1": "a" * 64}
        return 200, canonical(
            {
                "fetch_contract": NORMAL_FETCH_CONTRACT,
                "state": "fetched",
                "acquisition": "normal-fetch",
                "binding": "gh-observe",
                "account": "ThomasMichon",
                "host": "github.com",
                "token": "ghs_binding_tok",
                "token_expires_at": None,
            }
        )

    # Missing/null expiry fails closed by default
    with pytest.raises(PlanError, match="no expiry"):
        fetch_vault_forge_credential(
            VaultTokenFetchRequest(
                origin="https://fleet-gateway:8443",
                principal="fleet-pull-requests",
                resource="vault",
                key_file=key_file,
                binding="gh-observe",
                controller_capabilities={"ctrl-1": cap_file},
                account="ThomasMichon",
                installation_id="v1",
                repository="ThomasMichon/copilot-extensions",
            ),
            exchange=fake_gw_binding_exchange,
            now_fn=lambda: now,
        )
    # Explicit bounded fallback succeeds
    gw_cred = fetch_vault_forge_credential(
        VaultTokenFetchRequest(
            origin="https://fleet-gateway:8443",
            principal="fleet-pull-requests",
            resource="vault",
            key_file=key_file,
            binding="gh-observe",
            controller_capabilities={"ctrl-1": cap_file},
            account="ThomasMichon",
            installation_id="v1",
            repository="ThomasMichon/copilot-extensions",
            allow_unattested_ttl_seconds=120,
        ),
        exchange=fake_gw_binding_exchange,
        now_fn=lambda: now,
    )
    assert gw_cred["token"] == "ghs_binding_tok" and gw_cred["expires_at"] == now + 120

    # Contradictory account/host in 200 response is rejected
    with pytest.raises(PlanError, match="account/host mismatch"):
        fetch_vault_forge_credential(
            VaultTokenFetchRequest(
                origin="https://fleet-gateway:8443",
                principal="fleet-pull-requests",
                resource="cloud2-vault",
                key_file=key_file,
                source="s",
                account="expected-acct",
                capability_file=cap_file,
                installation_id="v1",
                repository="org/repo",
            ),
            exchange=lambda _o, m, _p, _h, _b: (
                (200, canonical({"nonce": nonce, "profile": MACHINE_PROFILE}))
                if m == "GET"
                else (
                    200,
                    canonical(
                        {
                            "source": "s",
                            "account": "other-acct",
                            "recipient": "fleet-pull-requests",
                            "host": "github.com",
                            "action": "get-github-token",
                            "fetch_contract": NORMAL_FETCH_CONTRACT,
                            "installationId": "v1",
                            "acquisition": "normal-fetch",
                            "token": "tok",
                            "token_expires_at": now + 60,
                        }
                    ),
                )
            ),
            now_fn=lambda: now,
        )

    # Explicitly expired token expiry is refused rather than converted to +300s
    with pytest.raises(PlanError, match="expired"):
        fetch_vault_forge_credential(
            VaultTokenFetchRequest(
                origin="https://fleet-gateway:8443",
                principal="fleet-pull-requests",
                resource="cloud2-vault",
                key_file=key_file,
                source="s",
                account="a",
                capability_file=cap_file,
                installation_id="v1",
                repository="org/repo",
            ),
            exchange=lambda _o, m, _p, _h, _b: (
                (200, canonical({"nonce": nonce, "profile": MACHINE_PROFILE}))
                if m == "GET"
                else (
                    200,
                    canonical(
                        {
                            "source": "s",
                            "account": "a",
                            "recipient": "fleet-pull-requests",
                            "host": "github.com",
                            "action": "get-github-token",
                            "fetch_contract": NORMAL_FETCH_CONTRACT,
                            "installationId": "v1",
                            "acquisition": "normal-fetch",
                            "token": "tok_expired",
                            "expires_at": now - 10,
                        }
                    ),
                )
            ),
            now_fn=lambda: now,
        )

    # HTTP 503 on token-fetch fails closed
    with pytest.raises(PlanError, match="503"):
        fetch_vault_forge_credential(
            VaultTokenFetchRequest(
                origin="https://fleet-gateway:8443",
                principal="fleet-pull-requests",
                resource="cloud2-vault",
                key_file=key_file,
                source="s",
                account="a",
                capability_file=cap_file,
                installation_id="v1",
                repository="org/repo",
            ),
            exchange=lambda _o, m, _p, _h, _b: (
                (200, canonical({"nonce": nonce, "profile": MACHINE_PROFILE}))
                if m == "GET"
                else (503, b'{"error":"vault-offline"}')
            ),
        )


def test_vault_token_fetch_cli_refuses_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    key_file = tmp_path / "proof.pem"
    _write_p256_key(key_file)
    cap_file = _write_cap(tmp_path / "cap")
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    rc = main(
        [
            "vault-token-fetch",
            "--key-file",
            str(key_file),
            "--principal",
            "fleet-pull-requests",
            "--resource",
            "cloud2-vault",
            "--source",
            "copilot-extensions",
            "--account",
            "ThomasMichon",
            "--capability-file",
            str(cap_file),
            "--installation-id",
            "v1",
            "--repository",
            "ThomasMichon/copilot-extensions",
        ]
    )
    assert rc == 1
    assert "captured-output-required" in capsys.readouterr().err
