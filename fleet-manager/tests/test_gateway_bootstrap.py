"""Unit tests for unified Fleet Gateway PKI, principal keys, listener, and policy v4 bootstrap."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fleet_manager.__main__ import main
from fleet_manager.gateway_bootstrap import (
    DEFAULT_CALLERS,
    DEFAULT_DISJOINT_SLOTS,
    init_gateway_bundle,
    parse_extra_callers,
)
from fleet_manager.gateway_service_context import parse_context
from fleet_manager.gateway_service_listener import Listener
from fleet_manager.gateway_service_policy import ServiceAuthority
from fleet_manager.machine_identity import MachineIdentityVerifier, make_machine_proof
from fleet_manager.planning import PlanError
from joserfc.jwk import ECKey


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

    # Verify SANs, SKI, and AKI on generated CA and server cert (strict Python 3.13+ TLS)
    ca_cert = x509.load_pem_x509_certificate((bundle_dir / "tls" / "gateway-ca.pem").read_bytes())
    ca_ski = ca_cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
    cert = x509.load_pem_x509_certificate((bundle_dir / "tls" / "server-cert.pem").read_bytes())
    server_aki = cert.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value
    assert server_aki.key_identifier == ca_ski.digest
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

    # Refuses overwrite without --force, auto-advances revision on --force and reloads cleanly
    authority = ServiceAuthority(
        fleet="harness-fleet",
        gateway="ctrl-gateway",
        source=lambda: (bundle_dir / "config" / "policy.json").read_bytes(),
        clock=lambda: now + 20,
    )
    pub1 = authority.reload()
    assert pub1.revision == 1

    with pytest.raises(PlanError, match="--force"):
        init_gateway_bundle(
            output_dir=bundle_dir,
            fleet="harness-fleet",
            gateway="ctrl-gateway",
            now_epoch=now,
        )
    # Non-increasing explicit revision is refused before overwriting
    with pytest.raises(PlanError, match="must exceed existing revision"):
        init_gateway_bundle(
            output_dir=bundle_dir,
            fleet="harness-fleet",
            gateway="ctrl-gateway",
            revision=1,
            force=True,
            now_epoch=now + 100,
        )
    # Failed staged validation preserves existing bundle untouched
    old_ca = (bundle_dir / "tls" / "gateway-ca.pem").read_bytes()
    with pytest.raises(PlanError, match="remote-bind-not-authorized"):
        init_gateway_bundle(
            output_dir=bundle_dir,
            fleet="harness-fleet",
            gateway="ctrl-gateway",
            host="0.0.0.0",
            remote=False,
            force=True,
            now_epoch=now + 100,
        )
    assert (bundle_dir / "tls" / "gateway-ca.pem").read_bytes() == old_ca

    # Mid-publication failure on --force restores all incumbent files consistently
    import fleet_manager.gateway_bootstrap as gw_mod

    orig_write = gw_mod._write_private_file
    incumbent_key = (bundle_dir / "tls" / "server-key.pem").read_bytes()
    incumbent_cert = (bundle_dir / "tls" / "server-cert.pem").read_bytes()
    write_calls = {"n": 0}

    def flaky_write(path: Path, data: bytes, *, mode: int = 0o600) -> None:
        if path.parent.parent == bundle_dir:
            write_calls["n"] += 1
            if write_calls["n"] == 4:
                raise PlanError("injected mid-publication disk failure")
        orig_write(path, data, mode=mode)

    gw_mod._write_private_file = flaky_write
    try:
        with pytest.raises(PlanError, match="injected mid-publication"):
            init_gateway_bundle(
                output_dir=bundle_dir,
                fleet="harness-fleet",
                gateway="ctrl-gateway",
                force=True,
                now_epoch=now + 100,
            )
    finally:
        gw_mod._write_private_file = orig_write
    assert (bundle_dir / "tls" / "server-key.pem").read_bytes() == incumbent_key
    assert (bundle_dir / "tls" / "server-cert.pem").read_bytes() == incumbent_cert

    # Auto-advancing revision succeeds and live ServiceAuthority.reload() accepts it!
    refreshed = init_gateway_bundle(
        output_dir=bundle_dir,
        fleet="harness-fleet",
        gateway="ctrl-gateway",
        force=True,
        now_epoch=now + 100,
    )
    assert refreshed["revision"] == 2
    assert refreshed["policy_digest"] != summary["policy_digest"]
    pub2 = authority.reload()
    assert pub2.changed is True and pub2.revision == 2


def test_init_gateway_cli_local_only_dry_run_and_caller_conflict_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # --dry-run creates no files
    dry_dir = tmp_path / "dry-gw"
    rc_dry = main(
        [
            "init-gateway",
            "--output-dir",
            str(dry_dir),
            "--fleet",
            "demo-fleet",
            "--gateway",
            "demo-gw",
            "--local-only",
            "--dry-run",
        ]
    )
    assert rc_dry == 0
    dry_doc = json.loads(capsys.readouterr().out)
    assert dry_doc["dry_run"] is True
    assert dry_doc["host"] == "127.0.0.1"
    assert not dry_dir.exists()

    # --local-only succeeds end-to-end and binds 127.0.0.1
    local_dir = tmp_path / "local-gw"
    rc_local = main(
        [
            "init-gateway",
            "--output-dir",
            str(local_dir),
            "--fleet",
            "demo-fleet",
            "--gateway",
            "demo-gw",
            "--local-only",
        ]
    )
    assert rc_local == 0
    local_doc = json.loads(capsys.readouterr().out)
    assert local_doc["host"] == "127.0.0.1"
    assert Listener.load(local_dir / "config" / "listener.json").host == "127.0.0.1"

    # Conflicting method sets for the same caller principal are rejected (no silent widening)
    with pytest.raises(PlanError, match="widen authorization"):
        init_gateway_bundle(
            output_dir=tmp_path / "conflict-gw",
            fleet="demo-fleet",
            gateway="demo-gw",
            callers=(
                ("dev", ("vault",), ("GET",)),
                ("dev", ("dispatch",), ("POST",)),
            ),
        )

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
