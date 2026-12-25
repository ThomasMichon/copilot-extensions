"""Tests for service-contract.json specs, signed suite-release.json, locks, and OCI release builder."""

from __future__ import annotations

import copy
import importlib.util
import json
import re
from pathlib import Path
from typing import Any

import pytest
from fleet_manager.planning import PlanError
from fleet_manager.suite_release import (
    DEFAULT_SERVICE_CONTRACT_PATHS,
    SERVICE_CONTRACT_SCHEMA,
    SUITE_RELEASE_LOCK_SCHEMA,
    SUITE_RELEASE_SCHEMA,
    build_suite_release_document,
    build_suite_release_lock,
    discover_service_contracts,
    generate_ed25519_keypair,
    load_trusted_public_keys,
    resolve_host_app_versions,
    resolve_locked_release,
    sign_suite_release,
    validate_service_contract,
    verify_suite_release,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMIT_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
PINNED_PYTHON_BASE = (
    "docker.io/library/python:3.12-slim@"
    "sha256:1234567890abcdef1234567890abcdef1234567890abcdef1234567890abcdef"
)


def _sample_digests(contracts: dict[str, dict[str, Any]]) -> dict[str, str]:
    digests: dict[str, str] = {}
    for idx, service_ref in enumerate(sorted(contracts), start=1):
        digests[service_ref] = f"sha256:{idx:064x}"
    return digests


def _build_signed_release(
    *,
    release_id: str = "v2026.12.1",
    key_id: str = "release-key-1",
) -> tuple[dict[str, Any], dict[str, Any], dict[str, str], bytes]:
    priv, _pub, pub_b64 = generate_ed25519_keypair()
    contracts = discover_service_contracts(REPO_ROOT)
    host_apps = resolve_host_app_versions(REPO_ROOT)
    digests = _sample_digests(contracts)
    services: dict[str, dict[str, Any]] = {}
    for ref, entry in sorted(contracts.items()):
        c = entry["contract"]
        services[ref] = {
            "service_id": c["service_id"],
            "domain": c["domain"],
            "template_id": c["template_id"],
            "image": f"{c['image_name']}@{digests[ref]}",
            "service_contract_sha256": entry["contract_sha256"],
            "protocol_versions": c["protocol_versions"],
            "state_schema_version": c["state_compatibility"]["schema_version"],
            "compatible_from": c["state_compatibility"]["compatible_from"],
            "readiness_probe": c["readiness_probe"],
        }
    unsigned = build_suite_release_document(
        release_id=release_id,
        git_commit=COMMIT_SHA,
        published_at=1797500000,
        host_apps=host_apps,
        services=services,
    )
    signed = sign_suite_release(unsigned, key_id=key_id, private_key_bytes=priv)
    trusted = {key_id: pub_b64}
    verified = verify_suite_release(signed, trusted_public_keys=trusted)
    lock = build_suite_release_lock(verified)
    return signed, lock, trusted, priv


def test_all_six_committed_service_contracts_and_containerfiles_aligned() -> None:
    contracts = discover_service_contracts(REPO_ROOT)
    assert len(contracts) == 6
    assert len(DEFAULT_SERVICE_CONTRACT_PATHS) == 6
    expected_refs = {
        "services/dispatch",
        "services/pr",
        "services/index",
        "services/chat",
        "services/ssh",
        "services/gateway",
    }
    assert set(contracts) == expected_refs
    for ref, entry in contracts.items():
        contract = entry["contract"]
        assert contract["schema"] == SERVICE_CONTRACT_SCHEMA
        assert contract["config_mount"] == {"path": "/config", "read_only": True}
        assert contract["state_mount"] == {"path": "/state", "read_only": False}
        uid = contract["non_root_uid"]
        assert uid > 0
        assert contract["state_compatibility"]["retention_policy"] == "preserve-on-delete"
        probe = contract["readiness_probe"]
        assert probe["type"] in ("http", "tcp", "exec")
        assert isinstance(probe["auth_required"], bool)

        containerfile = REPO_ROOT / Path(contract["containerfile"])
        assert containerfile.is_file(), f"Missing Containerfile for {ref}"
        text = containerfile.read_text(encoding="utf-8")
        # No all-zero placeholder base digest in Containerfile
        assert "0" * 64 not in text
        # No mismatchable SERVICE_UID / GATEWAY_UID ARG overrides; exact UID/GID alignment everywhere
        assert "SERVICE_UID" not in text and "SERVICE_GID" not in text
        assert "GATEWAY_UID" not in text and "GATEWAY_GID" not in text
        assert f"USER {uid}:{uid}" in text
        assert f"--gid {uid}" in text
        assert f"--uid {uid}" in text
        assert f"-o {uid} -g {uid} /state" in text
        assert "HEALTHCHECK " in text
        assert "PYTHON_BASE" in text
        assert "/config" in text and "/state" in text

    # Chat serves /health with auth_required=True
    chat_contract = contracts["services/chat"]["contract"]
    assert chat_contract["health_path"] == "/health"
    assert chat_contract["readiness_probe"]["path"] == "/health"
    assert chat_contract["readiness_probe"]["auth_required"] is True

    # Dispatch explicitly binds port 8788 via env and CMD --port, and declares auth-aware readiness
    dispatch_cf = (REPO_ROOT / "services/dispatch/Containerfile").read_text(encoding="utf-8")
    assert "AGENT_DISPATCH_PORT=8788" in dispatch_cf
    assert 'CMD ["serve", "--port", "8788"]' in dispatch_cf
    assert "agent_dispatch.config import client_token" in dispatch_cf
    dispatch_probe = contracts["services/dispatch"]["contract"]["readiness_probe"]
    assert dispatch_probe["type"] == "http"
    assert dispatch_probe["port"] == 8788
    assert dispatch_probe["auth_required"] is True
    assert dispatch_probe["credential_source"] == {"kind": "env", "name": "AGENT_DISPATCH_TOKEN"}

    # Gateway uses a real runtime TCP listener probe; SSH is outbound-registered with an exec probe
    gw_cf = (REPO_ROOT / "fleet-manager/containers/gateway/Containerfile").read_text(encoding="utf-8")
    ssh_cf = (REPO_ROOT / "services/ssh/Containerfile").read_text(encoding="utf-8")
    chat_cf = (REPO_ROOT / "services/chat/Containerfile").read_text(encoding="utf-8")
    index_cf = (REPO_ROOT / "services/index/Containerfile").read_text(encoding="utf-8")
    assert "socket.create_connection" in gw_cf
    assert not re.search(r'HEALTHCHECK.*import fleet_manager\.gateway_service_server"', gw_cf, re.DOTALL)
    assert contracts["services/gateway"]["contract"]["readiness_probe"]["type"] == "tcp"

    # SSH registers an outbound Gateway channel (no inbound default_port; exec readiness probe)
    ssh_contract = contracts["services/ssh"]["contract"]
    assert ssh_contract["default_port"] is None
    assert ssh_contract["health_path"] is None
    assert ssh_contract["readiness_probe"]["type"] == "exec"
    assert "--check-ready" in ssh_contract["readiness_probe"]["command"]
    assert "--check-ready" in ssh_cf and "--readiness-file" in ssh_cf
    assert "--home-dir /state/home" in ssh_cf and "HOME=/state/home" in ssh_cf
    assert '"--data-dir", "/state/data"' in ssh_cf
    assert "AGENT_SSH_PORT" not in ssh_cf and "socket.create_connection" not in ssh_cf

    # Builder stages copy required setup.py build resources from libs/ and canonical scripts
    pr_cf = (REPO_ROOT / "services/pr/Containerfile").read_text(encoding="utf-8")
    assert "COPY libs/" in pr_cf
    assert "COPY plugins/ai-attribution/scripts/" in pr_cf
    assert "COPY libs/versioned-runtime" in chat_cf
    assert "COPY libs/installer-engine" in chat_cf
    assert "COPY libs/versioned-runtime" in index_cf
    assert "agent-procutil @ file:///src/libs/agent-procutil" in index_cf
    assert "/tmp/wheel-overrides.txt" in index_cf
    assert "--override /tmp/wheel-overrides.txt" in index_cf
    assert "COPY libs/versioned-runtime" in ssh_cf
    assert "COPY libs/installer-engine" in ssh_cf


def test_service_contract_rejects_root_uid_writable_config_or_missing_probe() -> None:
    contracts = discover_service_contracts(REPO_ROOT)
    sample = copy.deepcopy(contracts["services/chat"]["contract"])

    bad_uid = copy.deepcopy(sample)
    bad_uid["non_root_uid"] = 0
    with pytest.raises(PlanError):
        validate_service_contract(bad_uid)

    bad_cfg = copy.deepcopy(sample)
    bad_cfg["config_mount"] = {"path": "/config", "read_only": False}
    with pytest.raises(PlanError):
        validate_service_contract(bad_cfg)

    bad_retention = copy.deepcopy(sample)
    bad_retention["state_compatibility"]["retention_policy"] = "delete-on-delete"
    with pytest.raises(PlanError):
        validate_service_contract(bad_retention)

    missing_probe = copy.deepcopy(sample)
    del missing_probe["readiness_probe"]
    with pytest.raises(PlanError):
        validate_service_contract(missing_probe)

    mismatched_probe_path = copy.deepcopy(sample)
    mismatched_probe_path["readiness_probe"]["path"] = "/wrong"
    with pytest.raises(PlanError, match="health_path"):
        validate_service_contract(mismatched_probe_path)

    # default_port=null requires an exec readiness probe (never tcp/http)
    null_port_tcp = copy.deepcopy(contracts["services/gateway"]["contract"])
    null_port_tcp["default_port"] = None
    with pytest.raises(PlanError, match="exec readiness_probe"):
        validate_service_contract(null_port_tcp)

    # health_path=null is rejected for http readiness probes
    null_health_http = copy.deepcopy(contracts["services/dispatch"]["contract"])
    null_health_http["health_path"] = None
    with pytest.raises(PlanError, match="non-null health_path"):
        validate_service_contract(null_health_http)

    # Authenticated http readiness probe without credential_source is rejected
    missing_cred = copy.deepcopy(contracts["services/dispatch"]["contract"])
    del missing_cred["readiness_probe"]["credential_source"]
    with pytest.raises(PlanError, match="credential_source"):
        validate_service_contract(missing_cred)

    # Unauthenticated readiness probe declaring credential_source is rejected
    unauth_with_cred = copy.deepcopy(contracts["services/dispatch"]["contract"])
    unauth_with_cred["readiness_probe"]["auth_required"] = False
    with pytest.raises(PlanError, match="auth_required=true"):
        validate_service_contract(unauth_with_cred)


def test_signed_suite_release_and_lock_require_exact_sha256_pin() -> None:
    signed, lock, trusted, _priv = _build_signed_release()
    assert signed["schema"] == SUITE_RELEASE_SCHEMA
    assert lock["schema"] == SUITE_RELEASE_LOCK_SCHEMA
    exact_sha = str(lock["suite_release_sha256"])

    # Exact raw hex or sha256:<hex> content-digest pin succeeds
    verified = resolve_locked_release(
        signed,
        lock,
        trusted_public_keys=trusted,
        expected_release_lock=exact_sha,
    )
    assert verified.release_id == "v2026.12.1"
    assert verified.signer_key_id == "release-key-1"
    assert len(verified.services) == 6
    assert verified.service_for_ref("services/pull-requests") == verified.services["services/pr"]

    verified_prefixed = resolve_locked_release(
        signed,
        lock,
        trusted_public_keys=trusted,
        expected_release_lock=f"sha256:{exact_sha}",
    )
    assert verified_prefixed.document_sha256 == exact_sha

    # Display release_id alone is REJECTED for Fleet.spec.releaseLock
    with pytest.raises(PlanError, match="suite_release_sha256"):
        resolve_locked_release(
            signed,
            lock,
            trusted_public_keys=trusted,
            expected_release_lock="v2026.12.1",
        )


def test_verify_suite_release_rejects_unsigned_tampered_unknown_key_and_mutable_tag() -> None:
    signed, lock, trusted, priv = _build_signed_release()

    # Unsigned release fails closed
    unsigned = {k: v for k, v in signed.items() if k != "signature"}
    with pytest.raises(PlanError, match="unsigned"):
        verify_suite_release(unsigned, trusted_public_keys=trusted)

    # Tampered payload fails closed
    tampered_payload = copy.deepcopy(signed)
    tampered_payload["published_at"] = 1797509999
    with pytest.raises(PlanError, match="payload_sha256"):
        verify_suite_release(tampered_payload, trusted_public_keys=trusted)

    # Tampered signature fails closed
    tampered_sig = copy.deepcopy(signed)
    sig_val = str(tampered_sig["signature"]["value"])
    tampered_sig["signature"]["value"] = ("B" if sig_val[0] == "A" else "A") + sig_val[1:]
    with pytest.raises(PlanError, match="signature verification failed"):
        verify_suite_release(tampered_sig, trusted_public_keys=trusted)

    # Unknown signer key fails closed
    _other_priv, _other_pub, other_b64 = generate_ed25519_keypair()
    with pytest.raises(PlanError, match="not trusted"):
        verify_suite_release(signed, trusted_public_keys={"other-key": other_b64})

    # Mutable :latest image tag rejected at build and verify
    mutable = copy.deepcopy(unsigned)
    mutable["services"]["services/chat"]["image"] = (
        "ghcr.io/copilot-extensions/agent-chat-service:latest"
    )
    with pytest.raises(PlanError, match="immutable @sha256"):
        sign_suite_release(mutable, key_id="release-key-1", private_key_bytes=priv)

    # All-zero digest rejected
    zero_img = copy.deepcopy(unsigned)
    zero_img["services"]["services/chat"]["image"] = (
        "ghcr.io/copilot-extensions/agent-chat-service@sha256:" + "0" * 64
    )
    with pytest.raises(PlanError, match="all-zero"):
        sign_suite_release(zero_img, key_id="release-key-1", private_key_bytes=priv)

    # Lock digest mismatch fails closed
    bad_lock = copy.deepcopy(lock)
    bad_lock["services"]["services/chat"]["image_digest"] = "sha256:" + "f" * 64
    with pytest.raises(PlanError, match="digest mismatch"):
        resolve_locked_release(signed, bad_lock, trusted_public_keys=trusted)

    # Wrong releaseLock sha256 fails closed
    with pytest.raises(PlanError, match="releaseLock"):
        resolve_locked_release(
            signed,
            lock,
            trusted_public_keys=trusted,
            expected_release_lock="f" * 64,
        )


def test_load_trusted_public_keys_formats(tmp_path: Path) -> None:
    _priv, _pub, pub_b64 = generate_ed25519_keypair()
    keyset_file = tmp_path / "keys.json"
    keyset_file.write_text(json.dumps({"keys": {"ci-key": pub_b64}}), encoding="utf-8")
    assert load_trusted_public_keys(keyset_file) == {"ci-key": pub_b64}

    single_file = tmp_path / "single.json"
    single_file.write_text(
        json.dumps({"key_id": "ci-key", "public_key": pub_b64}), encoding="utf-8"
    )
    assert load_trusted_public_keys(single_file) == {"ci-key": pub_b64}


def _load_builder_module() -> Any:
    script_path = REPO_ROOT / "tools" / "build-suite-oci-release.py"
    spec = importlib.util.spec_from_file_location("build_suite_oci_release", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_build_suite_oci_release_forbids_synthetic_signing_and_zero_base_digests(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_builder_module()
    priv, _pub, pub_b64 = generate_ed25519_keypair()
    key_path = tmp_path / "release.key"
    key_path.write_bytes(priv)
    out_release = tmp_path / "suite-release.json"
    out_lock = tmp_path / "suite-release.lock.json"

    # 1. All-zero base image digest rejected
    with pytest.raises(ValueError, match="non-zero"):
        module.main(
            [
                "--repo-root",
                str(REPO_ROOT),
                "--release-id",
                "v2026.12.2",
                "--git-commit",
                COMMIT_SHA,
                "--python-base",
                "docker.io/library/python:3.12-slim@sha256:" + "0" * 64,
                "--dry-run",
            ]
        )

    # 2. --dry-run strictly forbids signing or writing suite-release.json / lock
    with pytest.raises(ValueError, match="forbids signing"):
        module.main(
            [
                "--repo-root",
                str(REPO_ROOT),
                "--release-id",
                "v2026.12.2",
                "--git-commit",
                COMMIT_SHA,
                "--python-base",
                PINNED_PYTHON_BASE,
                "--signing-key",
                str(key_path),
                "--output-release",
                str(out_release),
                "--dry-run",
            ]
        )
    assert not out_release.exists()
    assert not out_lock.exists()

    # 3. Clean --dry-run emits build plan ONLY with real pinned base digest
    rc_dry = module.main(
        [
            "--repo-root",
            str(REPO_ROOT),
            "--release-id",
            "v2026.12.2",
            "--git-commit",
            COMMIT_SHA,
            "--python-base",
            PINNED_PYTHON_BASE,
            "--dry-run",
        ]
    )
    assert rc_dry == 0
    plan_doc = json.loads(capsys.readouterr().out)
    assert plan_doc["dry_run"] is True
    assert "suite_release" not in plan_doc
    assert len(plan_doc["services"]) == 6

    # 4. Non-dry-run signing requires verified pushed digests (--digests-file or --digest-dir)
    with pytest.raises(ValueError, match="verified pushed digests"):
        module.main(
            [
                "--repo-root",
                str(REPO_ROOT),
                "--release-id",
                "v2026.12.2",
                "--git-commit",
                COMMIT_SHA,
                "--python-base",
                PINNED_PYTHON_BASE,
                "--signing-key",
                str(key_path),
                "--output-release",
                str(out_release),
            ]
        )

    # 5. Real verified pushed digests from --digests-file sign and lock cleanly
    contracts = discover_service_contracts(REPO_ROOT)
    digests_file = tmp_path / "pushed-digests.json"
    digests_file.write_text(json.dumps(_sample_digests(contracts)), encoding="utf-8")
    rc_sign = module.main(
        [
            "--repo-root",
            str(REPO_ROOT),
            "--release-id",
            "v2026.12.2",
            "--git-commit",
            COMMIT_SHA,
            "--python-base",
            PINNED_PYTHON_BASE,
            "--digests-file",
            str(digests_file),
            "--signing-key",
            str(key_path),
            "--key-id",
            "ci-signer",
            "--output-release",
            str(out_release),
            "--output-lock",
            str(out_lock),
        ]
    )
    assert rc_sign == 0
    capsys.readouterr()
    release_doc = json.loads(out_release.read_text(encoding="utf-8"))
    lock_doc = json.loads(out_lock.read_text(encoding="utf-8"))
    verified = resolve_locked_release(
        release_doc,
        lock_doc,
        trusted_public_keys={"ci-signer": pub_b64},
        expected_release_lock=lock_doc["suite_release_sha256"],
    )
    assert len(verified.services) == 6
    assert "fleet-manager" in verified.host_apps
    assert verified.services["services/chat"].readiness_probe is not None


def test_all_containerfiles_enforce_governed_dependency_cutoff_and_offline_wheel_install() -> None:
    contracts = discover_service_contracts(REPO_ROOT)
    assert len(contracts) == 6
    for ref, entry in sorted(contracts.items()):
        containerfile = REPO_ROOT / Path(entry["contract"]["containerfile"])
        text = containerfile.read_text(encoding="utf-8")
        # Configured feed + 7-day dependency cutoff enforced via canonical installer_dependency_policy
        assert "ARG PYTHON_INDEX_URL=https://pypi.org/simple/" in text, ref
        assert 'ARG UV_EXCLUDE_NEWER="7 days"' in text, ref
        assert "UV_EXCLUDE_NEWER=${UV_EXCLUDE_NEWER}" in text, ref
        assert "installer_dependency_policy" in text and "prepare_uv_install" in text, ref
        # Build + compile enforce governed cutoff and generate hashes for external deps
        assert 'uv build --no-cache --exclude-newer "${CUTOFF}" --wheel --out-dir /wheels' in text, ref
        assert 'uv pip compile --no-cache --exclude-newer "${CUTOFF}" --generate-hashes' in text, ref
        assert "--only-binary=:all: --require-hashes" in text, ref
        # Final venv installation is strictly offline from admitted wheels only;
        # uv pip install installs wheels non-editably by default and rejects --no-editable.
        assert "uv pip install --offline --no-index --find-links /wheels --only-binary :all:" in text, ref
        assert "--no-editable" not in text and "--editable" not in text, ref
    pr_cf = (REPO_ROOT / "services/pr/Containerfile").read_text(encoding="utf-8")
    assert "if name in seen.values(): continue" in pr_cf
    assert '"agent-pull-requests": "[fleet]"' in pr_cf
    assert '"fleet-manager": "[service-gateway]"' in pr_cf
    # Runtime stage installs curl + ca-certificates required by github_batch_http and azure_devops providers
    assert "apt-get install -y --no-install-recommends curl ca-certificates" in pr_cf
    assert "command -v curl" in pr_cf


def test_dispatch_containerfile_healthcheck_sends_runtime_token_when_configured() -> None:
    import http.server
    import os
    import subprocess
    import sys
    import threading

    dispatch_cf = (REPO_ROOT / "services/dispatch/Containerfile").read_text(encoding="utf-8")
    match = re.search(r'CMD \["python", "-I", "-c", "(.*)"\]', dispatch_cf)
    assert match is not None
    probe_code = json.loads('"' + match.group(1) + '"')

    expected_token = "dispatch-probe-test-token-value"
    expected_auth = ("Bea" + "rer ") + expected_token

    class _AuthHealthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/health":
                self.send_response(404)
                self.end_headers()
                return
            if self.headers.get("Authorization") != expected_auth:
                self.send_response(401)
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _AuthHealthHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        plugin_src = str(REPO_ROOT / "plugins/agent-dispatch/src")
        base_env = {k: v for k, v in os.environ.items() if k != "AGENT_DISPATCH_TOKEN"}
        base_env["AGENT_DISPATCH_PORT"] = str(port)
        base_env["PYTHONPATH"] = plugin_src
        # Note: -I ignores PYTHONPATH, so run without -I only to locate uninstalled repo src here.
        unauth = subprocess.run(
            [sys.executable, "-c", probe_code],
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert unauth.returncode != 0

        authed = subprocess.run(
            [sys.executable, "-c", probe_code],
            env={**base_env, "AGENT_DISPATCH_TOKEN": expected_token},
            capture_output=True,
            text=True,
            check=False,
        )
        assert authed.returncode == 0, authed.stderr
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

