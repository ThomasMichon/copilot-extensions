"""Tests for per-container Gateway Vault token client and declarative runtime policy."""

from __future__ import annotations

import datetime
import hashlib
import importlib
import importlib.util
import json
import os
import ssl
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from agent_vault import cli, config, federated_relay_config
from agent_vault.gateway_token_client import (
    ENV_AUTH_MODE,
    ENV_CA,
    ENV_CONDUIT,
    ENV_ORIGIN,
    FORGE_CREDENTIAL_SCHEMA,
    FORGE_CREDENTIAL_VERSION,
    NORMAL_FETCH_CONTRACT,
    GatewayTokenClientError,
    GatewayTokenError,
    bearer_auth_headers,
    fetch_gateway_forge_credential,
    load_source_capabilities,
)

PLUGIN = Path(__file__).resolve().parents[1]
CAPABILITY_A = "synthetic-example-linux1-capability-0001"
CAPABILITY_B = "synthetic-example-win1-capability-00002"
EXAMPLE_TENANT = "00000000-0000-0000-0000-000000000001"
EXAMPLE_RESOURCE = "api://example-gateway"


def _create_tls_bundle(
    tmp_path: Path, hostname: str = "example-gateway",
) -> tuple[Path, Path, Path]:
    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "example-fleet-ca")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    server_key = ec.generate_private_key(ec.SECP256R1())
    server_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    server_cert = (
        x509.CertificateBuilder()
        .subject_name(server_name)
        .issuer_name(ca_name)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(hostname)]),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    ca_pem = tmp_path / "gateway-ca.pem"
    cert_pem = tmp_path / "gateway-server.pem"
    key_pem = tmp_path / "gateway-server.key"
    ca_pem.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_pem.write_bytes(server_cert.public_bytes(serialization.Encoding.PEM))
    key_pem.write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    return ca_pem, cert_pem, key_pem


@contextmanager
def _tls_gateway_server(
    cert_pem: Path,
    key_pem: Path,
    handler_fn: Callable[[str, str, dict[str, str], bytes], tuple[int, dict[str, Any]]],
) -> Iterator[tuple[int, list[dict[str, Any]]]]:
    recorded: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def _dispatch(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b""
            headers_map = {k.lower(): v for k, v in self.headers.items()}
            recorded.append({
                "method": self.command,
                "path": self.path,
                "headers": headers_map,
                "body": raw_body,
            })
            status, payload = handler_fn(self.command, self.path, headers_map, raw_body)
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            self._dispatch()

        def do_POST(self) -> None:
            self._dispatch()

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert_pem), keyfile=str(key_pem))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], recorded
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _write_private_json(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o600)
    return path


def test_bearer_auth_headers_constructs_exact_value_without_masking() -> None:
    headers = bearer_auth_headers("synthetic-entra-token-42")
    expected_prefix = "Bea" + "rer "
    assert headers == {"Authorization": expected_prefix + "synthetic-entra-token-42"}
    assert headers["Authorization"].startswith("Bearer ")
    with pytest.raises(GatewayTokenError):
        bearer_auth_headers("bad token with space")


def test_entra_pumped_token_multi_source_failover_and_expiry_propagation(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    ca_pem, cert_pem, key_pem = _create_tls_bundle(tmp_path, "example-gateway")
    expected_expiry = int(now) + 1800

    def handle(
        _method: str, path: str, _headers: dict[str, str], body: bytes,
    ) -> tuple[int, dict[str, Any]]:
        assert path == "/vault/token-fetch"
        req = json.loads(body.decode("utf-8"))
        assert req == {
            "fetch_contract": NORMAL_FETCH_CONTRACT,
            "binding": "example-gh-binding",
            "sources": {
                "example-linux1": CAPABILITY_A,
                "example-win1": CAPABILITY_B,
            },
        }
        return 200, {
            "fetch_contract": NORMAL_FETCH_CONTRACT,
            "state": "fetched",
            "acquisition": "normal-fetch",
            "token": "synthetic-forge-gh-0001",
            "token_expires_at": expected_expiry,
            "binding": "example-gh-binding",
            "account": "example-user",
            "host": "github.com",
        }

    cap_a = tmp_path / "cap-a.txt"
    cap_b = tmp_path / "cap-b.txt"
    cap_a.write_text(CAPABILITY_A + "\n", encoding="ascii")
    cap_b.write_text(CAPABILITY_B + "\n", encoding="ascii")
    sources = load_source_capabilities([
        f"example-linux1={cap_a}",
        f"example-win1={cap_b}",
    ])

    token_file = _write_private_json(
        tmp_path / "entra-token.json",
        {
            "token": "synthetic-pumped-entra-0001",
            "expires_at": now + 600,
            "resource": EXAMPLE_RESOURCE,
            "tenant": EXAMPLE_TENANT,
        },
    )

    with _tls_gateway_server(cert_pem, key_pem, handle) as (port, recorded):
        conduit_file = _write_private_json(
            tmp_path / "gateway-conduit.json",
            {
                "schema": "fleet-manager.gateway-conduit",
                "version": 2,
                "gateway_origin": "https://example-gateway:8787",
                "connect_host": "127.0.0.1",
                "connect_port": port,
                "generation": "gen-1",
                "state": "ready",
                "expires_at": now + 8.0,
            },
        )
        cred = fetch_gateway_forge_credential(
            gateway_origin="https://example-gateway:8787",
            gateway_ca=str(ca_pem),
            conduit_file=str(conduit_file),
            auth_mode="entra-pumped-token",
            binding="example-gh-binding",
            sources=sources,
            provider="github",
            api_base="https://api.github.com",
            repository="example-org/example-repo",
            token_file=str(token_file),
            resource=EXAMPLE_RESOURCE,
            tenant=EXAMPLE_TENANT,
            now=now,
        )

    assert len(recorded) == 1
    assert recorded[0]["headers"]["host"] == "example-gateway:8787"
    expected_auth = "Bea" + "rer " + "synthetic-pumped-entra-0001"
    assert recorded[0]["headers"]["authorization"] == expected_auth
    doc = cred.to_dict()
    assert doc == {
        "schema": FORGE_CREDENTIAL_SCHEMA,
        "version": FORGE_CREDENTIAL_VERSION,
        "token": "synthetic-forge-gh-0001",
        "expires_at": expected_expiry,
        "forge": {
            "provider": "github",
            "api_base": "https://api.github.com",
            "repository": "example-org/example-repo",
            "permission": "observe",
            "authentication": "bearer",
        },
    }
    assert "synthetic-forge-gh-0001" not in repr(cred)


def test_unattested_expiry_fails_closed_unless_explicitly_opted_in(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    ca_pem, cert_pem, key_pem = _create_tls_bundle(tmp_path, "example-gateway")
    token_file = _write_private_json(
        tmp_path / "entra-token.json",
        {
            "token": "synthetic-pumped-entra-0002",
            "expires_at": now + 600,
            "resource": EXAMPLE_RESOURCE,
            "tenant": EXAMPLE_TENANT,
        },
    )
    returned_expiry: list[object] = [None]
    returned_binding: list[str] = ["example-gh-binding"]
    returned_host: list[str] = ["github.com"]

    def handle(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes,
    ) -> tuple[int, dict[str, Any]]:
        return 200, {
            "fetch_contract": NORMAL_FETCH_CONTRACT,
            "state": "fetched",
            "acquisition": "normal-fetch",
            "token": "synthetic-forge-token-0001",
            "token_expires_at": returned_expiry[0],
            "binding": returned_binding[0],
            "account": "example-user",
            "host": returned_host[0],
        }

    with _tls_gateway_server(cert_pem, key_pem, handle) as (port, _recorded):
        conduit_file = _write_private_json(
            tmp_path / "gateway-conduit.json",
            {
                "schema": "fleet-manager.gateway-conduit",
                "version": 2,
                "gateway_origin": "https://example-gateway:8787",
                "connect_host": "127.0.0.1",
                "connect_port": port,
                "generation": "gen-1",
                "state": "ready",
                "expires_at": now + 8.0,
            },
        )
        # Missing, non-int, and expired token_expires_at all fail closed by default.
        for bad_expiry in (None, now + 120.5, True, int(now), int(now) - 1):
            returned_expiry[0] = bad_expiry
            with pytest.raises(GatewayTokenClientError, match="unattested_token_expiry"):
                fetch_gateway_forge_credential(
                    gateway_origin="https://example-gateway:8787",
                    gateway_ca=str(ca_pem),
                    conduit_file=str(conduit_file),
                    auth_mode="entra-pumped-token",
                    binding="example-gh-binding",
                    sources={"example-linux1": CAPABILITY_A},
                    provider="github",
                    api_base="https://api.github.com",
                    repository="example-org/example-repo",
                    token_file=str(token_file),
                    resource=EXAMPLE_RESOURCE,
                    tenant=EXAMPLE_TENANT,
                    now=now,
                )

        # Explicit bounded opt-in works for github/generic when token_expires_at is absent.
        returned_expiry[0] = None
        cred = fetch_gateway_forge_credential(
            gateway_origin="https://example-gateway:8787",
            gateway_ca=str(ca_pem),
            conduit_file=str(conduit_file),
            auth_mode="entra-pumped-token",
            binding="example-gh-binding",
            sources={"example-linux1": CAPABILITY_A},
            provider="github",
            api_base="https://api.github.com",
            repository="example-org/example-repo",
            token_file=str(token_file),
            resource=EXAMPLE_RESOURCE,
            tenant=EXAMPLE_TENANT,
            unattested_ttl_seconds=120,
            now=now,
        )
        assert cred.expires_at == int(now) + 120

        # Out-of-bounds unattested_ttl_seconds is rejected.
        bad_ttls: list[Any] = [0, 301, True]
        for bad_ttl in bad_ttls:
            with pytest.raises(GatewayTokenClientError, match="invalid-unattested-ttl-seconds"):
                fetch_gateway_forge_credential(
                    gateway_origin="https://example-gateway:8787",
                    gateway_ca=str(ca_pem),
                    conduit_file=str(conduit_file),
                    auth_mode="entra-pumped-token",
                    binding="example-gh-binding",
                    sources={"example-linux1": CAPABILITY_A},
                    provider="github",
                    api_base="https://api.github.com",
                    repository="example-org/example-repo",
                    token_file=str(token_file),
                    resource=EXAMPLE_RESOURCE,
                    tenant=EXAMPLE_TENANT,
                    unattested_ttl_seconds=bad_ttl,
                    now=now,
                )

        # azure-devops NEVER allows unattested TTL and requires attested int expiry.
        returned_binding[0] = "example-ado-binding"
        returned_host[0] = "dev.azure.com"
        with pytest.raises(
            GatewayTokenClientError, match="unattested-ttl-forbidden-for-azure-devops",
        ):
            fetch_gateway_forge_credential(
                gateway_origin="https://example-gateway:8787",
                gateway_ca=str(ca_pem),
                conduit_file=str(conduit_file),
                auth_mode="entra-pumped-token",
                binding="example-ado-binding",
                sources={"example-linux1": CAPABILITY_A},
                provider="azure-devops",
                api_base="https://dev.azure.com/example-org",
                repository="example-project/example-repo",
                token_file=str(token_file),
                resource=EXAMPLE_RESOURCE,
                tenant=EXAMPLE_TENANT,
                unattested_ttl_seconds=60,
                now=now,
            )

        returned_expiry[0] = int(now) + 1500
        ado_cred = fetch_gateway_forge_credential(
            gateway_origin="https://example-gateway:8787",
            gateway_ca=str(ca_pem),
            conduit_file=str(conduit_file),
            auth_mode="entra-pumped-token",
            binding="example-ado-binding",
            sources={"example-linux1": CAPABILITY_A},
            provider="azure-devops",
            api_base="https://dev.azure.com/example-org",
            repository="example-project/example-repo",
            token_file=str(token_file),
            resource=EXAMPLE_RESOURCE,
            tenant=EXAMPLE_TENANT,
            now=now,
        )
        assert ado_cred.expires_at == int(now) + 1500
        assert ado_cred.to_dict()["forge"]["provider"] == "azure-devops"


def test_response_scope_verification_enforces_binding_and_host(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    ca_pem, cert_pem, key_pem = _create_tls_bundle(tmp_path, "example-gateway")
    token_file = _write_private_json(
        tmp_path / "entra-token.json",
        {
            "token": "synthetic-pumped-entra-scope",
            "expires_at": now + 600,
            "resource": EXAMPLE_RESOURCE,
            "tenant": EXAMPLE_TENANT,
        },
    )
    payload_box: list[dict[str, Any]] = [{}]

    def handle(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes,
    ) -> tuple[int, dict[str, Any]]:
        return 200, payload_box[0]

    with _tls_gateway_server(cert_pem, key_pem, handle) as (port, _recorded):
        conduit_file = _write_private_json(
            tmp_path / "gateway-conduit.json",
            {
                "schema": "fleet-manager.gateway-conduit",
                "version": 2,
                "gateway_origin": "https://example-gateway:8787",
                "connect_host": "127.0.0.1",
                "connect_port": port,
                "generation": "gen-scope",
                "state": "ready",
                "expires_at": now + 8.0,
            },
        )
        # Wrong binding is rejected.
        payload_box[0] = {
            "fetch_contract": NORMAL_FETCH_CONTRACT,
            "state": "fetched",
            "token": "synthetic-tok-1",
            "token_expires_at": int(now) + 600,
            "binding": "other-binding",
            "account": "example-user",
            "host": "github.com",
        }
        with pytest.raises(GatewayTokenClientError, match="binding-mismatch"):
            fetch_gateway_forge_credential(
                gateway_origin="https://example-gateway:8787",
                gateway_ca=str(ca_pem),
                conduit_file=str(conduit_file),
                auth_mode="entra-pumped-token",
                binding="expected-binding",
                sources={"example-linux1": CAPABILITY_A},
                provider="github",
                api_base="https://api.github.com",
                repository="example-org/example-repo",
                token_file=str(token_file),
                resource=EXAMPLE_RESOURCE,
                tenant=EXAMPLE_TENANT,
                now=now,
            )

        # Wrong host for github is rejected.
        payload_box[0] = {
            "fetch_contract": NORMAL_FETCH_CONTRACT,
            "state": "fetched",
            "token": "synthetic-tok-2",
            "token_expires_at": int(now) + 600,
            "binding": "expected-binding",
            "account": "example-user",
            "host": "dev.azure.com",
        }
        with pytest.raises(GatewayTokenClientError, match="host-mismatch"):
            fetch_gateway_forge_credential(
                gateway_origin="https://example-gateway:8787",
                gateway_ca=str(ca_pem),
                conduit_file=str(conduit_file),
                auth_mode="entra-pumped-token",
                binding="expected-binding",
                sources={"example-linux1": CAPABILITY_A},
                provider="github",
                api_base="https://api.github.com",
                repository="example-org/example-repo",
                token_file=str(token_file),
                resource=EXAMPLE_RESOURCE,
                tenant=EXAMPLE_TENANT,
                now=now,
            )

        # api.github.com <-> github.com is rejected for non-github (gitea) provider.
        payload_box[0]["host"] = "github.com"
        with pytest.raises(GatewayTokenClientError, match="host-mismatch"):
            fetch_gateway_forge_credential(
                gateway_origin="https://example-gateway:8787",
                gateway_ca=str(ca_pem),
                conduit_file=str(conduit_file),
                auth_mode="entra-pumped-token",
                binding="expected-binding",
                sources={"example-linux1": CAPABILITY_A},
                provider="gitea",
                api_base="https://api.github.com",
                repository="example-org/example-repo",
                token_file=str(token_file),
                resource=EXAMPLE_RESOURCE,
                tenant=EXAMPLE_TENANT,
                now=now,
            )

        # Uncanonical provider ("generic") is refused.
        with pytest.raises(GatewayTokenClientError, match="invalid-provider"):
            fetch_gateway_forge_credential(
                gateway_origin="https://example-gateway:8787",
                gateway_ca=str(ca_pem),
                conduit_file=str(conduit_file),
                auth_mode="entra-pumped-token",
                binding="expected-binding",
                sources={"example-linux1": CAPABILITY_A},
                provider="generic",
                api_base="https://gitea.example.test",
                repository="example-org/example-repo",
                token_file=str(token_file),
                resource=EXAMPLE_RESOURCE,
                tenant=EXAMPLE_TENANT,
                now=now,
            )

        # Missing host (even when account is also absent) fails closed unconditionally.
        payload_box[0] = {
            "fetch_contract": NORMAL_FETCH_CONTRACT,
            "state": "fetched",
            "token": "synthetic-tok-no-host",
            "token_expires_at": int(now) + 600,
            "binding": "expected-binding",
        }
        with pytest.raises(GatewayTokenClientError, match="invalid-response-host"):
            fetch_gateway_forge_credential(
                gateway_origin="https://example-gateway:8787",
                gateway_ca=str(ca_pem),
                conduit_file=str(conduit_file),
                auth_mode="entra-pumped-token",
                binding="expected-binding",
                sources={"example-linux1": CAPABILITY_A},
                provider="github",
                api_base="https://api.github.com",
                repository="example-org/example-repo",
                token_file=str(token_file),
                resource=EXAMPLE_RESOURCE,
                tenant=EXAMPLE_TENANT,
                now=now,
            )

        # Bounded GitHub Enterprise Cloud .ghe.com <-> api.<sub.ghe.com> mapping.
        payload_box[0] = {
            "fetch_contract": NORMAL_FETCH_CONTRACT,
            "state": "fetched",
            "token": "synthetic-tok-ghe",
            "token_expires_at": int(now) + 600,
            "binding": "expected-binding",
            "account": "example-user",
            "host": "example.ghe.com",
        }
        ghe_cred = fetch_gateway_forge_credential(
            gateway_origin="https://example-gateway:8787",
            gateway_ca=str(ca_pem),
            conduit_file=str(conduit_file),
            auth_mode="entra-pumped-token",
            binding="expected-binding",
            sources={"example-linux1": CAPABILITY_A},
            provider="github",
            api_base="https://api.example.ghe.com",
            repository="example-org/example-repo",
            token_file=str(token_file),
            resource=EXAMPLE_RESOURCE,
            tenant=EXAMPLE_TENANT,
            now=now,
        )
        assert ghe_cred.token == "synthetic-tok-ghe"

        # Cross-tenant or multi-label .ghe.com mismatch is rejected.
        for bad_ghe_host in ("other.ghe.com", "a.b.ghe.com"):
            payload_box[0]["host"] = bad_ghe_host
            with pytest.raises(GatewayTokenClientError, match="host-mismatch"):
                fetch_gateway_forge_credential(
                    gateway_origin="https://example-gateway:8787",
                    gateway_ca=str(ca_pem),
                    conduit_file=str(conduit_file),
                    auth_mode="entra-pumped-token",
                    binding="expected-binding",
                    sources={"example-linux1": CAPABILITY_A},
                    provider="github",
                    api_base="https://api.example.ghe.com",
                    repository="example-org/example-repo",
                    token_file=str(token_file),
                    resource=EXAMPLE_RESOURCE,
                    tenant=EXAMPLE_TENANT,
                    now=now,
                )

        # Canonical ForgeScope consumer-compatibility check across github, gitea, azure-devops,
        # including spaced and Unicode Azure DevOps Project/repo names.
        gateway_contract = importlib.import_module("fleet_manager.gateway_contract")
        for prov, api_base, host, repo, auth_scheme in (
            (
                "github",
                "https://api.github.com",
                "github.com",
                "example-org/example-repo",
                "bearer",
            ),
            (
                "gitea",
                "https://gitea.example.test",
                "gitea.example.test",
                "example-org/example-repo",
                "bearer",
            ),
            (
                "azure-devops",
                "https://example.visualstudio.com/example-project",
                "example.visualstudio.com",
                "Example Project/Example Repo",
                "bearer",
            ),
            (
                "azure-devops",
                "https://dev.azure.com/example-org",
                "dev.azure.com",
                "Übersicht Project/répô-1",
                "basic",
            ),
        ):
            payload_box[0] = {
                "fetch_contract": NORMAL_FETCH_CONTRACT,
                "state": "fetched",
                "token": f"synthetic-tok-{prov}-{auth_scheme}",
                "token_expires_at": int(now) + 600,
                "binding": "expected-binding",
                "account": "example-user",
                "host": host,
            }
            issued = fetch_gateway_forge_credential(
                gateway_origin="https://example-gateway:8787",
                gateway_ca=str(ca_pem),
                conduit_file=str(conduit_file),
                auth_mode="entra-pumped-token",
                binding="expected-binding",
                sources={"example-linux1": CAPABILITY_A},
                provider=prov,
                api_base=api_base,
                repository=repo,
                authentication=auth_scheme,
                token_file=str(token_file),
                resource=EXAMPLE_RESOURCE,
                tenant=EXAMPLE_TENANT,
                now=now,
            )
            doc = issued.to_dict()
            scope = gateway_contract.ForgeScope.load(doc["forge"])
            assert scope.provider == prov
            assert scope.api_base == api_base
            assert scope.repository == repo
            assert scope.permission == "observe"
            assert scope.authentication == auth_scheme

        # Malformed repository names and non-observe permissions fail BEFORE any HTTP fetch.
        calls_before = len(_recorded)
        for bad_repo in (
            "single-segment",
            "a/b/c",
            " leading/repo",
            "proj/trailing ",
            "../repo",
            "proj/.",
            "proj/repo?x=1",
            "proj/repo#frag",
            "proj/repo%20name",
            "proj\\bad/repo",
            "proj/repo\nline",
            "p/" + ("é" * 130),
        ):
            with pytest.raises(GatewayTokenClientError, match="invalid-forge-repository"):
                fetch_gateway_forge_credential(
                    gateway_origin="https://example-gateway:8787",
                    gateway_ca=str(ca_pem),
                    conduit_file=str(conduit_file),
                    auth_mode="entra-pumped-token",
                    binding="expected-binding",
                    sources={"example-linux1": CAPABILITY_A},
                    provider="azure-devops",
                    api_base="https://dev.azure.com/example-org",
                    repository=bad_repo,
                    token_file=str(token_file),
                    resource=EXAMPLE_RESOURCE,
                    tenant=EXAMPLE_TENANT,
                    now=now,
                )
        for bad_perm in ("write", "admin", "read", ""):
            with pytest.raises(GatewayTokenClientError, match="unsupported-forge-permission"):
                fetch_gateway_forge_credential(
                    gateway_origin="https://example-gateway:8787",
                    gateway_ca=str(ca_pem),
                    conduit_file=str(conduit_file),
                    auth_mode="entra-pumped-token",
                    binding="expected-binding",
                    sources={"example-linux1": CAPABILITY_A},
                    provider="github",
                    api_base="https://api.github.com",
                    repository="example-org/example-repo",
                    permission=bad_perm,
                    token_file=str(token_file),
                    resource=EXAMPLE_RESOURCE,
                    tenant=EXAMPLE_TENANT,
                    now=now,
                )
        assert len(_recorded) == calls_before

        payload_box[0]["host"] = "other.visualstudio.com"
        with pytest.raises(GatewayTokenClientError, match="host-mismatch"):
            fetch_gateway_forge_credential(
                gateway_origin="https://example-gateway:8787",
                gateway_ca=str(ca_pem),
                conduit_file=str(conduit_file),
                auth_mode="entra-pumped-token",
                binding="expected-binding",
                sources={"example-linux1": CAPABILITY_A},
                provider="azure-devops",
                api_base="https://example.visualstudio.com/example-project",
                repository="example-project/example-repo",
                token_file=str(token_file),
                resource=EXAMPLE_RESOURCE,
                tenant=EXAMPLE_TENANT,
                now=now,
            )


def test_machine_proof_flow_verifies_against_machine_identity_verifier(tmp_path: Path) -> None:
    machine_identity = importlib.import_module("fleet_manager.machine_identity")
    planning = importlib.import_module("fleet_manager.planning")
    jwk_mod = importlib.import_module("joserfc.jwk")

    now = int(time.time())
    ca_pem, cert_pem, key_pem = _create_tls_bundle(tmp_path, "example-gateway")
    caller_key = ec.generate_private_key(ec.SECP256R1())
    caller_pem = tmp_path / "caller-proof.pem"
    caller_pem.write_bytes(
        caller_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    if os.name == "posix":
        os.chmod(caller_pem, 0o600)

    pub_jwk = planning.canonical(
        jwk_mod.ECKey.import_key(caller_key.public_key()).as_dict(private=False),
    )
    verifier = machine_identity.MachineIdentityVerifier(
        audience="example-gateway-audience",
        bindings=(
            machine_identity.MachineBinding(
                principal="example-container-1",
                kind="caller",
                resource="vault",
                public_key=pub_jwk,
                expires_at=now + 3600,
            ),
        ),
        trust_valid_until=now + 3600,
        clock=lambda: now,
    )
    nonce = verifier.nonce

    def handle(
        method: str, path: str, headers: dict[str, str], body: bytes,
    ) -> tuple[int, dict[str, Any]]:
        if method == "GET" and path == "/_fleet/machine-challenge":
            return 200, {"nonce": nonce, "profile": machine_identity.PROFILE}
        assert method == "POST" and path == "/vault/token-fetch"
        auth = headers["authorization"]
        scheme = "Fleet-" + "Machine "
        assert auth.startswith(scheme)
        principal = auth[len(scheme):]
        proof = headers["fleet-machine-proof"]
        identity = verifier.verify(
            principal,
            proof,
            method="POST",
            target_uri="https://example-gateway:8787/vault/token-fetch",
            kind="caller",
            resource="vault",
            content_digest=hashlib.sha256(body).hexdigest(),
        )
        assert identity.subject == "example-container-1"
        return 200, {
            "fetch_contract": NORMAL_FETCH_CONTRACT,
            "state": "fetched",
            "acquisition": "normal-fetch",
            "token": "synthetic-machine-token-0001",
            "token_expires_at": now + 900,
            "binding": "example-gh-binding",
            "account": "example-user",
            "host": "github.com",
        }

    with _tls_gateway_server(cert_pem, key_pem, handle) as (port, recorded):
        conduit_file = _write_private_json(
            tmp_path / "gateway-conduit.json",
            {
                "schema": "fleet-manager.gateway-conduit",
                "version": 2,
                "gateway_origin": "https://example-gateway:8787",
                "connect_host": "127.0.0.1",
                "connect_port": port,
                "generation": "gen-2",
                "state": "ready",
                "expires_at": now + 8.0,
            },
        )
        cred = fetch_gateway_forge_credential(
            gateway_origin="https://example-gateway:8787",
            gateway_ca=str(ca_pem),
            conduit_file=str(conduit_file),
            auth_mode="machine-proof",
            binding="example-gh-binding",
            sources={"example-linux1": CAPABILITY_A},
            provider="github",
            api_base="https://api.github.com",
            repository="example-org/example-repo",
            principal="example-container-1",
            audience="example-gateway-audience",
            resource="vault",
            proof_key_file=str(caller_pem),
            now=float(now),
        )

    assert len(recorded) == 2
    assert cred.token == "synthetic-machine-token-0001"
    assert cred.expires_at == now + 900


def test_cli_gateway_token_subcommand_reads_container_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    now = time.time()
    ca_pem, cert_pem, key_pem = _create_tls_bundle(tmp_path, "example-gateway")
    cap_a = tmp_path / "cap-a.txt"
    cap_a.write_text(CAPABILITY_A, encoding="ascii")
    token_file = _write_private_json(
        tmp_path / "entra-token.json",
        {
            "token": "synthetic-cli-entra-0001",
            "expires_at": now + 600,
            "resource": EXAMPLE_RESOURCE,
            "tenant": EXAMPLE_TENANT,
        },
    )

    def handle(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes,
    ) -> tuple[int, dict[str, Any]]:
        return 200, {
            "fetch_contract": NORMAL_FETCH_CONTRACT,
            "state": "fetched",
            "acquisition": "normal-fetch",
            "token": "synthetic-cli-forge-0001",
            "token_expires_at": int(now) + 1200,
            "binding": "example-binding",
            "account": "example-user",
            "host": "github.com",
        }

    with _tls_gateway_server(cert_pem, key_pem, handle) as (port, _recorded):
        conduit_file = _write_private_json(
            tmp_path / "gateway-conduit.json",
            {
                "schema": "fleet-manager.gateway-conduit",
                "version": 2,
                "gateway_origin": "https://example-gateway:8787",
                "connect_host": "127.0.0.1",
                "connect_port": port,
                "generation": "gen-cli",
                "state": "ready",
                "expires_at": now + 8.0,
            },
        )
        monkeypatch.setenv(ENV_ORIGIN, "https://example-gateway:8787")
        monkeypatch.setenv(ENV_CA, str(ca_pem))
        monkeypatch.setenv(ENV_CONDUIT, str(conduit_file))
        monkeypatch.setenv(ENV_AUTH_MODE, "entra-pumped-token")

        rc = cli.main([
            "gateway-token",
            "--binding", "example-binding",
            "--source", f"example-linux1={cap_a}",
            "--provider", "github",
            "--api-base", "https://api.github.com",
            "--repository", "example-org/example-repo",
            "--token-file", str(token_file),
            "--resource", EXAMPLE_RESOURCE,
            "--tenant", EXAMPLE_TENANT,
        ])

    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema"] == FORGE_CREDENTIAL_SCHEMA
    assert out["version"] == FORGE_CREDENTIAL_VERSION
    assert out["token"] == "synthetic-cli-forge-0001"
    assert out["expires_at"] == int(now) + 1200


def test_refuses_untrusted_ca_and_duplicate_sources(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    server_dir = tmp_path / "server"
    other_dir = tmp_path / "other"
    server_dir.mkdir()
    other_dir.mkdir()
    _ca_pem, cert_pem, key_pem = _create_tls_bundle(server_dir, "example-gateway")
    wrong_ca, _c2, _k2 = _create_tls_bundle(other_dir, "example-gateway")

    cap_a = tmp_path / "cap-a.txt"
    cap_a.write_text(CAPABILITY_A, encoding="ascii")
    with pytest.raises(GatewayTokenError, match="duplicate"):
        load_source_capabilities([f"example-linux1={cap_a}", f"example-linux1={cap_a}"])

    token_file = _write_private_json(
        tmp_path / "entra-token.json",
        {
            "token": "synthetic-pumped-entra-0003",
            "expires_at": now + 600,
            "resource": EXAMPLE_RESOURCE,
            "tenant": EXAMPLE_TENANT,
        },
    )
    with _tls_gateway_server(cert_pem, key_pem, lambda *_: (200, {})) as (port, _):
        conduit_file = _write_private_json(
            tmp_path / "gateway-conduit.json",
            {
                "schema": "fleet-manager.gateway-conduit",
                "version": 2,
                "gateway_origin": "https://example-gateway:8787",
                "connect_host": "127.0.0.1",
                "connect_port": port,
                "generation": "gen-bad-ca",
                "state": "ready",
                "expires_at": now + 8.0,
            },
        )
        with pytest.raises(GatewayTokenError, match="gateway-request-failed"):
            fetch_gateway_forge_credential(
                gateway_origin="https://example-gateway:8787",
                gateway_ca=str(wrong_ca),
                conduit_file=str(conduit_file),
                auth_mode="entra-pumped-token",
                binding="example-binding",
                sources={"example-linux1": CAPABILITY_A},
                provider="github",
                api_base="https://api.github.com",
                repository="example-org/example-repo",
                token_file=str(token_file),
                resource=EXAMPLE_RESOURCE,
                tenant=EXAMPLE_TENANT,
                now=now,
            )


def _load_runtime_profile_script(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(PLUGIN / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "vault_runtime_profile_declarative",
        PLUGIN / "scripts" / "runtime_profile.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        (
            {"enabled": True, "vault": "example-vault"},
            {"runtime_profile": "base", "windows_scheduled_task": False},
        ),
        (
            {"enabled": True, "vault": "example-vault", "runtime_profile": "ssh"},
            {"runtime_profile": "ssh", "windows_scheduled_task": False},
        ),
        (
            {
                "enabled": True,
                "vault": "example-vault",
                "runtime_profile": "federated-relay",
                "windows_scheduled_task": True,
            },
            {"runtime_profile": "federated-relay", "windows_scheduled_task": True},
        ),
        (
            {
                "enabled": True,
                "vault": "example-vault",
                "runtime_profile": "ssh-federated-relay",
                "windows_scheduled_task": False,
            },
            {"runtime_profile": "ssh-federated-relay", "windows_scheduled_task": False},
        ),
    ],
)
def test_declarative_repo_runtime_policy_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    document: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    rp = _load_runtime_profile_script(monkeypatch)
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    assert rp.resolve_repo_runtime_policy(repo_dir) == {
        "runtime_profile": "base",
        "windows_scheduled_task": False,
    }
    assert federated_relay_config.resolve_declarative_runtime_policy(repo_dir) == {
        "runtime_profile": "base",
        "windows_scheduled_task": False,
    }

    cfg_file = repo_dir / ".agent-vault.json"
    cfg_file.write_text(json.dumps(document), encoding="utf-8")

    assert rp.resolve_repo_runtime_policy(repo_dir) == expected
    assert rp.resolve_repo_runtime_policy(cfg_file) == expected
    assert federated_relay_config.resolve_declarative_runtime_policy(repo_dir) == expected
    assert federated_relay_config.resolve_declarative_runtime_policy(cfg_file) == expected

    rc = rp.main(["--root", str(tmp_path / "rt"), "repo-policy", "--repo-config", str(repo_dir)])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == expected


@pytest.mark.parametrize(
    "bad_doc",
    [
        {"runtime_profile": "unknown"},
        {"runtime_profile": True},
        {"windows_scheduled_task": "invalid"},
        {"windows_scheduled_task": 1},
        {"windows_scheduled_task": None},
    ],
)
def test_declarative_repo_runtime_policy_rejects_invalid_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_doc: dict[str, Any],
) -> None:
    rp = _load_runtime_profile_script(monkeypatch)
    cfg_file = tmp_path / ".agent-vault.json"
    cfg_file.write_text(json.dumps(bad_doc), encoding="utf-8")

    with pytest.raises(ValueError):
        rp.resolve_repo_runtime_policy(cfg_file)
    with pytest.raises(ValueError):
        federated_relay_config.resolve_declarative_runtime_policy(cfg_file)


def test_conduit_revalidated_before_fetch_and_refuses_rotation_or_expiry(tmp_path: Path) -> None:
    machine_identity = importlib.import_module("fleet_manager.machine_identity")

    now = 1_700_000_000.0
    ca_pem, cert_pem, key_pem = _create_tls_bundle(tmp_path, "example-gateway")
    caller_key = ec.generate_private_key(ec.SECP256R1())
    caller_pem = tmp_path / "caller-proof.pem"
    caller_pem.write_bytes(
        caller_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    if os.name == "posix":
        os.chmod(caller_pem, 0o600)

    conduit_path = tmp_path / "gateway-conduit.json"
    mode_box = ["rotate"]
    clock_now = [now]
    nonce = "A" * 43

    def handle(
        method: str, path: str, _headers: dict[str, str], _body: bytes,
    ) -> tuple[int, dict[str, Any]]:
        assert method == "GET" and path == "/_fleet/machine-challenge"
        if mode_box[0] == "rotate":
            current = json.loads(conduit_path.read_text(encoding="utf-8"))
            current["generation"] = "gen-rotated"
            _write_private_json(conduit_path, current)
        else:
            clock_now[0] = now + 9.0
        return 200, {"nonce": nonce, "profile": machine_identity.PROFILE}

    with _tls_gateway_server(cert_pem, key_pem, handle) as (port, recorded):
        _write_private_json(
            conduit_path,
            {
                "schema": "fleet-manager.gateway-conduit",
                "version": 2,
                "gateway_origin": "https://example-gateway:8787",
                "connect_host": "127.0.0.1",
                "connect_port": port,
                "generation": "gen-initial",
                "state": "ready",
                "expires_at": now + 8.0,
            },
        )
        with pytest.raises(GatewayTokenClientError, match="conduit-generation-changed"):
            fetch_gateway_forge_credential(
                gateway_origin="https://example-gateway:8787",
                gateway_ca=str(ca_pem),
                conduit_file=str(conduit_path),
                auth_mode="machine-proof",
                binding="example-gh-binding",
                sources={"example-linux1": CAPABILITY_A},
                provider="github",
                api_base="https://api.github.com",
                repository="example-org/example-repo",
                principal="example-container-1",
                audience="example-gateway-audience",
                resource="vault",
                proof_key_file=str(caller_pem),
                clock=lambda: clock_now[0],
            )
        assert len(recorded) == 1

        mode_box[0] = "expire"
        clock_now[0] = now
        with pytest.raises(GatewayTokenClientError, match="conduit-expired"):
            fetch_gateway_forge_credential(
                gateway_origin="https://example-gateway:8787",
                gateway_ca=str(ca_pem),
                conduit_file=str(conduit_path),
                auth_mode="machine-proof",
                binding="example-gh-binding",
                sources={"example-linux1": CAPABILITY_A},
                provider="github",
                api_base="https://api.github.com",
                repository="example-org/example-repo",
                principal="example-container-1",
                audience="example-gateway-audience",
                resource="vault",
                proof_key_file=str(caller_pem),
                clock=lambda: clock_now[0],
            )
        assert len(recorded) == 2


def test_cli_refuses_interactive_tty_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cap_a = tmp_path / "cap-a.txt"
    cap_a.write_text(CAPABILITY_A, encoding="ascii")
    called = False

    def forbidden_fetch(**_kwargs: object) -> Any:
        nonlocal called
        called = True
        raise AssertionError("fetch must not run when stdout is a TTY")

    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(
        "agent_vault.gateway_token_client.fetch_gateway_forge_credential",
        forbidden_fetch,
    )
    rc = cli.main([
        "gateway-token",
        "--binding", "example-binding",
        "--source", f"example-linux1={cap_a}",
        "--provider", "github",
        "--api-base", "https://api.github.com",
        "--repository", "example-org/example-repo",
        "--gateway-origin", "https://example-gateway:8787",
        "--auth-mode", "entra-pumped-token",
    ])
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert "interactive terminal" in captured.err
    assert not called


def test_machine_proof_missing_optional_deps_raises_clear_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ca_pem, _cert_pem, _key_pem = _create_tls_bundle(tmp_path, "example-gateway")
    fake_key = tmp_path / "proof.pem"
    fake_key.write_text("placeholder", encoding="ascii")
    if os.name == "posix":
        os.chmod(fake_key, 0o600)

    real_import_module = importlib.import_module

    def blocked_import_module(name: str, package: str | None = None) -> Any:
        if name.startswith(("cryptography", "joserfc", "fleet_manager")):
            raise ModuleNotFoundError(f"No module named {name!r}")
        return real_import_module(name, package)

    monkeypatch.setattr(importlib, "import_module", blocked_import_module)
    with pytest.raises(GatewayTokenClientError, match="federated-relay-profile-unavailable"):
        fetch_gateway_forge_credential(
            gateway_origin="https://example-gateway:8787",
            gateway_ca=str(ca_pem),
            auth_mode="machine-proof",
            binding="example-gh-binding",
            sources={"example-linux1": CAPABILITY_A},
            provider="github",
            api_base="https://api.github.com",
            repository="example-org/example-repo",
            principal="example-container-1",
            audience="example-gateway-audience",
            resource="vault",
            proof_key_file=str(fake_key),
            now=1_700_000_000.0,
        )


def test_config_validation_and_active_runtime_profile_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # config._validate_config_data accepts declarative fields in repo .agent-vault.json.
    config._validate_config_data(
        {
            "enabled": True,
            "vault": "example-vault",
            "runtime_profile": "federated-relay",
            "windows_scheduled_task": True,
        },
        "repository vault configuration",
    )
    config._validate_config_data(
        {
            "enabled": True,
            "vault": "example-vault",
            "runtime_profile": "ssh-federated-relay",
            "windows_scheduled_task": "enabled",
        },
        "repository vault configuration",
    )
    with pytest.raises(RuntimeError, match="runtime_profile must be"):
        config._validate_config_data(
            {"enabled": True, "runtime_profile": "bogus"},
            "repository vault configuration",
        )
    # Native global config still requires string windows_scheduled_task policy for install.ps1.
    with pytest.raises(RuntimeError, match="windows_scheduled_task must be"):
        config._validate_config_data(
            {"enabled": True, "windows_scheduled_task": True},
            "global vault configuration",
            allow_native_only=True,
        )

    # Wire resolve_repo_runtime_profile into runtime_profile.py active selection path.
    rp = _load_runtime_profile_script(monkeypatch)
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / ".agent-vault.json").write_text(
        json.dumps({
            "enabled": True,
            "vault": "example-vault",
            "runtime_profile": "federated-relay",
            "windows_scheduled_task": "enabled",
        }),
        encoding="utf-8",
    )
    assert rp.resolve_repo_runtime_profile(repo_dir) == "federated-relay"
    assert rp.resolve_repo_runtime_policy(repo_dir) == {
        "runtime_profile": "federated-relay",
        "windows_scheduled_task": True,
    }
    assert federated_relay_config.resolve_declarative_runtime_policy(repo_dir) == {
        "runtime_profile": "federated-relay",
        "windows_scheduled_task": True,
    }

    root = tmp_path / "runtime"
    rp.persist_profile(root, "base")
    payload = tmp_path / "payload"
    (payload / "src").mkdir(parents=True)
    (payload / "pyproject.toml").write_text(
        '[project]\nname="agent-vault"\nversion="1.2.3"\n',
        encoding="utf-8",
    )
    assert rp.selected_profile(root, repo_config=repo_dir) == "federated-relay"
    selected = rp.selection(root, payload, repo_config=repo_dir)
    assert selected["profile"] == "federated-relay"
    assert selected["runtime_version"] == "1.2.3+federated-relay"
    # Explicit --profile overrides repo-declared profile.
    assert rp.selected_profile(root, "ssh", repo_config=repo_dir) == "ssh"

    # Legacy .agent-vault.json omitting runtime_profile preserves recorded profile.
    legacy_repo = tmp_path / "legacy-repo"
    legacy_repo.mkdir()
    (legacy_repo / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "example-vault"}),
        encoding="utf-8",
    )
    rp.persist_profile(root, "ssh")
    assert rp.selected_profile(root, repo_config=legacy_repo) == "ssh"

    # CLI select --repo-config --persist applies the repo-declared profile.
    rc = rp.main([
        "--root", str(root),
        "select",
        "--repo-config", str(repo_dir),
        "--persist",
    ])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["profile"] == "federated-relay"
    assert rp.selected_profile(root) == "federated-relay"
