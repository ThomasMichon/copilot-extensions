"""Unit tests for unified Fleet Gateway PKI, principal keys, listener, and policy v4 bootstrap."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from joserfc.jwk import ECKey

from fleet_manager.__main__ import main
from fleet_manager.gateway_bootstrap import (
    DEFAULT_CALLERS,
    DEFAULT_DISJOINT_SLOTS,
    init_gateway_bundle,
    parse_extra_callers,
)
from fleet_manager.gateway_service_context import parse_context
from fleet_manager.gateway_service_listener import Listener
from fleet_manager.machine_identity import MachineIdentityVerifier, make_machine_proof
from fleet_manager.planning import PlanError


def test_init_gateway_bundle_generates_valid_pki_listener_and_policy_v4(tmp_path: Path) -> None:
    now = 1_766_100_000
    bundle_dir = tmp_path / "gateway"
    summary = init_gateway_bundle(
        output_dir=bundle_dir,
        fleet="harness-fleet",
        gateway="ctrl-gateway",
        origin="https://fleet-gateway:8443",
        port=8443,
        san_dns=("ctrl.internal.example",),
        san_ips=("10.201.0.10",),
        now_epoch=now,
    )

    assert summary["schema"] == "fleet-manager.gateway-bootstrap-summary"
    assert len(summary["slots"]) == 5
    assert set(summary["principals"]) == {
        "fleet-chat",
        "fleet-client",
        "fleet-dispatch",
        "fleet-index",
        "fleet-pull-requests",
        "fleet-vault",
    }

    # Verify SANs on generated server cert
    cert = x509.load_pem_x509_certificate((bundle_dir / "tls" / "server-cert.pem").read_bytes())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    dns_names = set(san.get_values_for_type(x509.DNSName))
    assert {"fleet-gateway", "localhost", "ctrl.internal.example"} <= dns_names
    ip_addrs = {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
    assert {"127.0.0.1", "10.201.0.10"} <= ip_addrs

    # Verify listener.json loads cleanly
    listener = Listener.load(bundle_dir / "config" / "listener.json")
    assert listener.origin == "https://fleet-gateway:8443"
    assert listener.certificate == "/run/tls/server-cert.pem"
    assert listener.key == "/run/tls/server-key.pem"

    # Verify policy.json parses via authoritative parse_context and verifies real ES256 proofs
    policy_raw = (bundle_dir / "config" / "policy.json").read_bytes()
    context, verifier = parse_context(policy_raw, lambda: now + 10)
    assert isinstance(verifier, MachineIdentityVerifier)
    assert len(context.manifest.slots) == 5

    client_pem = (bundle_dir / "keys" / "fleet-client.pem").read_bytes()
    loaded_key = serialization.load_pem_private_key(client_pem, password=None)
    assert isinstance(loaded_key, ec.EllipticCurvePrivateKey)
    client_jwk = ECKey.import_key(loaded_key)
    body = b'{"ping":true}'
    proof = make_machine_proof(
        client_jwk,
        principal="fleet-client",
        audience="https://fleet-gateway:8443",
        kind="caller",
        resource="dispatch",
        method="POST",
        target_uri="https://fleet-gateway:8443/api/v1/dispatch/tasks",
        nonce=verifier.nonce,
        body=body,
        now=now + 10,
    )
    verified = verifier.verify(
        "fleet-client",
        proof,
        method="POST",
        target_uri="https://fleet-gateway:8443/api/v1/dispatch/tasks",
        kind="caller",
        resource="dispatch",
        content_digest=hashlib.sha256(body).hexdigest(),
    )
    assert verified.subject == "fleet-client"

    # Refuses overwrite without --force, succeeds with --force
    with pytest.raises(PlanError, match="--force"):
        init_gateway_bundle(
            output_dir=bundle_dir,
            fleet="harness-fleet",
            gateway="ctrl-gateway",
            now_epoch=now,
        )
    refreshed = init_gateway_bundle(
        output_dir=bundle_dir,
        fleet="harness-fleet",
        gateway="ctrl-gateway",
        force=True,
        now_epoch=now + 100,
    )
    assert refreshed["policy_digest"] != summary["policy_digest"]


def test_init_gateway_cli_and_extra_caller_never_leak_private_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir = tmp_path / "cli-gw"
    rc = main(
        [
            "init-gateway",
            "--output-dir",
            str(out_dir),
            "--fleet",
            "demo-fleet",
            "--gateway",
            "demo-gw",
            "--extra-caller",
            "devbox-workstation=dispatch,pull-requests,vault:GET,POST",
        ]
    )
    assert rc == 0
    stdout = capsys.readouterr().out
    assert "BEGIN PRIVATE KEY" not in stdout
    doc = json.loads(stdout)
    assert "devbox-workstation" in doc["principals"]
    assert Path(doc["principals"]["devbox-workstation"]["key_file"]).is_file()

    # Unknown slot in extra caller fails closed
    with pytest.raises(PlanError, match="unknown"):
        parse_extra_callers(
            ["bad-caller=nonexistent-slot"],
            valid_slots=[s.name for s in DEFAULT_DISJOINT_SLOTS],
        )
    assert len(DEFAULT_CALLERS) == 2
