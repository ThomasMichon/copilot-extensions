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


def test_vault_token_fetch_cache_reuse_invalidation_and_503_retry(tmp_path: Path) -> None:
    key_file = tmp_path / "proof.pem"
    _write_p256_key(key_file)
    cap_file = _write_cap(tmp_path / "cap", "a" * 64)
    cache_dir = tmp_path / "token-cache"
    clock = [1_766_100_000]
    fetch_calls = 0
    nonce_seq = 0

    def fake_exchange(
        _orig: str, method: str, _path: str, _headers: Mapping[str, str], _body: bytes
    ) -> tuple[int, bytes]:
        nonlocal fetch_calls, nonce_seq
        if method == "GET":
            nonce_seq += 1
            return 200, canonical({"nonce": f"{nonce_seq:043d}", "profile": MACHINE_PROFILE})
        fetch_calls += 1
        if fetch_calls == 1:
            # Transient 503 on first attempt should retry with a fresh nonce and succeed.
            return 503, b'{"error":"service-unavailable"}'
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
                "token": f"ado_tok_{fetch_calls}",
                "token_expires_at": clock[0] + 1800,
                "resource": "499b84ac-1321-427f-aa17-267ca6975798",
                "tenant": "tenant-guid-1",
            }
        )

    sleeps: list[float] = []
    req = VaultTokenFetchRequest(
        origin="https://fleet-gateway:8443",
        principal="fleet-pull-requests",
        resource="vault-relay",
        key_file=key_file,
        source="ado-main",
        account="operator@example.com",
        capability_file=cap_file,
        installation_id="vault-1",
        repository="Contoso/sample-repo",
        host="dev.azure.com",
        action="get-azure-token",
        provider="azure-devops",
        api_base="https://contoso.visualstudio.com",
        azure_resource="499b84ac-1321-427f-aa17-267ca6975798",
        azure_tenant="tenant-guid-1",
        cache_dir=cache_dir,
    )

    c1 = fetch_vault_forge_credential(
        req, exchange=fake_exchange, now_fn=lambda: clock[0], sleep_fn=sleeps.append,
    )
    assert c1["token"] == "ado_tok_2"
    assert fetch_calls == 2
    assert nonce_seq == 2
    assert len(sleeps) == 1

    # Subsequent call well before expiry hits cache with zero Gateway roundtrips.
    clock[0] += 1500
    c2 = fetch_vault_forge_credential(
        req, exchange=fake_exchange, now_fn=lambda: clock[0], sleep_fn=sleeps.append,
    )
    assert c2["token"] == "ado_tok_2"
    assert fetch_calls == 2

    # Within the 60s safety skew margin, refreshes transparently.
    clock[0] += 250
    c3 = fetch_vault_forge_credential(
        req, exchange=fake_exchange, now_fn=lambda: clock[0], sleep_fn=sleeps.append,
    )
    assert c3["token"] == "ado_tok_3"
    assert fetch_calls == 3

    # Rotating capability file immediately misses cache even when token is fresh.
    _write_cap(cap_file, "b" * 64)
    c4 = fetch_vault_forge_credential(
        req, exchange=fake_exchange, now_fn=lambda: clock[0], sleep_fn=sleeps.append,
    )
    assert c4["token"] == "ado_tok_4"
    assert fetch_calls == 4

    # Changing loopback connect_port / trust config misses cache.
    req_alt_port = VaultTokenFetchRequest(
        origin=req.origin,
        principal=req.principal,
        resource=req.resource,
        key_file=req.key_file,
        source=req.source,
        account=req.account,
        capability_file=req.capability_file,
        installation_id=req.installation_id,
        repository=req.repository,
        host=req.host,
        action=req.action,
        provider=req.provider,
        api_base=req.api_base,
        azure_resource=req.azure_resource,
        azure_tenant=req.azure_tenant,
        connect_host="127.0.0.1",
        connect_port=18443,
        cache_dir=cache_dir,
    )
    c5 = fetch_vault_forge_credential(
        req_alt_port, exchange=fake_exchange, now_fn=lambda: clock[0], sleep_fn=sleeps.append,
    )
    assert c5["token"] == "ado_tok_5"
    assert fetch_calls == 5


def test_vault_token_fetch_single_flight_and_lock_timeout(tmp_path: Path) -> None:
    import threading
    import time as time_mod
    from fleet_manager.vault_token_cache import cache_key_lock, open_verified_cache_dir

    key_file = tmp_path / "proof.pem"
    _write_p256_key(key_file)
    cap_file = _write_cap(tmp_path / "cap", "c" * 64)
    cache_dir = tmp_path / "sf-cache"
    now = 1_766_100_000
    calls = 0
    calls_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    def slow_exchange(
        _orig: str, method: str, _path: str, _headers: Mapping[str, str], _body: bytes
    ) -> tuple[int, bytes]:
        nonlocal calls
        if method == "GET":
            return 200, canonical({"nonce": "B" * 43, "profile": MACHINE_PROFILE})
        with calls_lock:
            calls += 1
            n = calls
        entered.set()
        release.wait(timeout=5.0)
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
                "token": f"sf_tok_{n}",
                "token_expires_at": now + 1800,
                "resource": "499b84ac-1321-427f-aa17-267ca6975798",
                "tenant": "tenant-guid-1",
            }
        )

    req = VaultTokenFetchRequest(
        origin="https://fleet-gateway:8443",
        principal="fleet-pull-requests",
        resource="vault-relay",
        key_file=key_file,
        source="ado-main",
        account="operator@example.com",
        capability_file=cap_file,
        installation_id="vault-1",
        repository="Contoso/sample-repo",
        host="dev.azure.com",
        action="get-azure-token",
        provider="azure-devops",
        api_base="https://contoso.visualstudio.com",
        azure_resource="499b84ac-1321-427f-aa17-267ca6975798",
        azure_tenant="tenant-guid-1",
        cache_dir=cache_dir,
        timeout=5.0,
    )

    results: list[dict[str, object]] = []
    errors: list[BaseException] = []

    def worker(r: VaultTokenFetchRequest) -> None:
        try:
            results.append(fetch_vault_forge_credential(r, exchange=slow_exchange, now_fn=lambda: now))
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=(req,))
    t1.start()
    assert entered.wait(timeout=3.0)

    # A waiter with a short timeout fails closed on lock contention without issuing any HTTP request.
    short_req = VaultTokenFetchRequest(**{**req.__dict__, "timeout": 0.12})
    with pytest.raises(PlanError, match="cache lock timed out"):
        fetch_vault_forge_credential(short_req, exchange=slow_exchange, now_fn=lambda: now)
    assert calls == 1

    # A concurrent waiter with sufficient budget shares the single fetch once released.
    t2 = threading.Thread(target=worker, args=(req,))
    t2.start()
    time_mod.sleep(0.05)
    release.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert not errors
    assert calls == 1
    assert len(results) == 2
    assert results[0]["token"] == "sf_tok_1" and results[1]["token"] == "sf_tok_1"
    # Confirm lock helper can also be acquired cleanly after workers exit.
    dir_fd = open_verified_cache_dir(cache_dir)
    try:
        with cache_key_lock(cache_dir, dir_fd, "sanity", deadline=time_mod.monotonic() + 2.0):
            pass
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


def test_vault_token_cache_rejects_unsafe_directories_without_mutating(tmp_path: Path) -> None:
    import stat as stat_mod
    from fleet_manager.vault_token_cache import open_verified_cache_dir

    # Relative path and traversal segments are refused fail-closed.
    with pytest.raises(PlanError, match="canonical absolute"):
        open_verified_cache_dir(Path("relative/cache"))
    with pytest.raises(PlanError, match="canonical absolute"):
        open_verified_cache_dir(tmp_path / "a" / ".." / "b")

    # Symlink cache_dir is refused.
    real_dir = tmp_path / "real-cache"
    real_dir.mkdir(mode=0o700)
    link_dir = tmp_path / "link-cache"
    try:
        link_dir.symlink_to(real_dir, target_is_directory=True)
    except OSError:
        pass
    else:
        with pytest.raises(PlanError, match="symlink|reparse"):
            open_verified_cache_dir(link_dir)

    # Existing shared-mode directory on POSIX is rejected WITHOUT chmod-ing it.
    if os.name != "nt":
        shared_dir = tmp_path / "shared-cache"
        shared_dir.mkdir(mode=0o755)
        os.chmod(shared_dir, 0o755)
        with pytest.raises(PlanError, match="owner-private"):
            open_verified_cache_dir(shared_dir)
        assert stat_mod.S_IMODE(shared_dir.lstat().st_mode) == 0o755
