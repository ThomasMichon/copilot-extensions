"""Strictly typed regression tests for az-login / get-azure-token support in AccountRelay."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from credential_relay.account_relay import AccountRelay
from credential_relay.sources.az_login import AzLoginSource

RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"
TENANT = "72f988bf-86f1-41af-91ab-2d7cd011db47"
LONG_TOKEN = "eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9." + ("a" * 3100) + ".sig"


def _write_policy(
    tmp_path: Path,
    *,
    resource: str = RESOURCE,
    tenant: str = TENANT,
    require_verification: bool | None = False,
    source_lease_seconds: int | None = None,
) -> tuple[Path, dict[str, str], str]:
    cap_file = tmp_path / "cap.txt"
    cap = "capability-for-azure-account-relay-test-0123456789"
    cap_file.write_text(cap, encoding="ascii")
    fields = {
        "source": "ado:example-org",
        "account": "user@example.com",
        "recipient": "pr-watch",
        "host": "dev.azure.com",
        "action": "get-azure-token",
    }
    provider: dict[str, Any] = {
        "kind": "az-login",
        "account": fields["account"],
        "host": fields["host"],
        "resource": resource,
        "tenant": tenant,
    }
    if require_verification is not None:
        provider["require_account_verification"] = require_verification
    grant: dict[str, Any] = {
        **fields,
        "provider": "ado-az",
        "capability_file": str(cap_file),
        "expires_at": time.time() + 3600,
    }
    if source_lease_seconds is not None:
        grant["source_lease_seconds"] = source_lease_seconds
    policy_path = tmp_path / "account-policy.json"
    policy_path.write_text(
        json.dumps(
            {
                "schema": "credential-relay.account-policy",
                "version": 1,
                "providers": {"ado-az": provider},
                "grants": [grant],
            }
        ),
        encoding="utf-8",
    )
    return policy_path, fields, cap


def _parse_kv(raw: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in raw.strip().splitlines():
        key, sep, val = line.partition("=")
        assert sep == "="
        result[key] = val
    return result


@pytest.mark.asyncio
async def test_az_login_relay_supports_long_token_real_expiry_and_source_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy_path, fields, cap = _write_policy(tmp_path, source_lease_seconds=300)
    future_expiry = int(time.time()) + 1800

    async def fake_resolve(
        self: AzLoginSource, action: str, req: dict[str, str], *, timeout: float = 30.0,
    ) -> str:
        assert action == "get-azure-token"
        assert req == {"resource": RESOURCE, "tenant": TENANT}
        return (
            f"protocol=https\nhost={RESOURCE}\ntoken={LONG_TOKEN}\n"
            f"tenant={TENANT}\nexpires_on={future_expiry}\n\n"
        )

    monkeypatch.setattr(AzLoginSource, "resolve", fake_resolve)
    relay = AccountRelay(str(policy_path))
    raw = await relay.resolve(fields, cap, source_lease=True)
    assert raw is not None
    parsed = _parse_kv(raw)
    assert parsed["token"] == LONG_TOKEN
    assert len(parsed["token"]) > 2048
    assert parsed["expires_on"] == str(future_expiry)
    assert parsed["resource"] == RESOURCE
    assert parsed["tenant"] == TENANT
    assert "lease_id" in parsed and "lease_expires_at" in parsed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_expiry",
    [
        "",
        "2026-12-16 14:53:20.000000",  # naive timestamp without timezone
        str(int(time.time()) - 10),     # already expired
        "nan",
    ],
)
async def test_az_login_relay_refuses_missing_naive_expired_or_nonfinite_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_expiry: str,
) -> None:
    policy_path, fields, cap = _write_policy(tmp_path)

    async def fake_resolve(
        self: AzLoginSource, action: str, req: dict[str, str], *, timeout: float = 30.0,
    ) -> str:
        expiry_line = f"expires_on={bad_expiry}\n" if bad_expiry else ""
        return (
            f"protocol=https\nhost={RESOURCE}\ntoken={LONG_TOKEN}\n"
            f"tenant={TENANT}\n{expiry_line}\n"
        )

    monkeypatch.setattr(AzLoginSource, "resolve", fake_resolve)
    relay = AccountRelay(str(policy_path))
    assert await relay.resolve(fields, cap) is None


@pytest.mark.asyncio
async def test_az_login_relay_refuses_wrong_tenant_wildcard_resource_and_failed_verifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    future_expiry = int(time.time()) + 1800

    # Wildcard resource rejected.
    (tmp_path / "wild").mkdir()
    wild_path, wild_fields, wild_cap = _write_policy(tmp_path / "wild", resource="*")
    assert await AccountRelay(str(wild_path)).resolve(wild_fields, wild_cap) is None

    # Wrong tenant returned by provider rejected.
    (tmp_path / "tenant").mkdir()
    t_path, t_fields, t_cap = _write_policy(tmp_path / "tenant")

    async def wrong_tenant(
        self: AzLoginSource, action: str, req: dict[str, str], *, timeout: float = 30.0,
    ) -> str:
        return (
            f"protocol=https\nhost={RESOURCE}\ntoken={LONG_TOKEN}\n"
            f"tenant=00000000-0000-0000-0000-000000000000\nexpires_on={future_expiry}\n\n"
        )

    monkeypatch.setattr(AzLoginSource, "resolve", wrong_tenant)
    assert await AccountRelay(str(t_path)).resolve(t_fields, t_cap) is None

    # Account verification required -> fail closed when absent or False, pass when True.
    (tmp_path / "verify").mkdir()
    v_path, v_fields, v_cap = _write_policy(tmp_path / "verify", require_verification=True)

    async def good_az(
        self: AzLoginSource, action: str, req: dict[str, str], *, timeout: float = 30.0,
    ) -> str:
        return (
            f"protocol=https\nhost={RESOURCE}\ntoken={LONG_TOKEN}\n"
            f"tenant={TENANT}\nexpires_on={future_expiry}\n\n"
        )

    monkeypatch.setattr(AzLoginSource, "resolve", good_az)
    assert await AccountRelay(str(v_path)).resolve(v_fields, v_cap) is None
    assert await AccountRelay(str(v_path), azure_account_verifier=lambda _t, _p: False).resolve(v_fields, v_cap) is None
    verified_raw = await AccountRelay(
        str(v_path), azure_account_verifier=lambda tok, cfg: tok == LONG_TOKEN and cfg["tenant"] == TENANT,
    ).resolve(v_fields, v_cap)
    assert verified_raw is not None
    assert _parse_kv(verified_raw)["token"] == LONG_TOKEN

    # Default omitted require_account_verification fails closed without verifier.
    (tmp_path / "default_verify").mkdir()
    d_path, d_fields, d_cap = _write_policy(tmp_path / "default_verify", require_verification=None)
    assert await AccountRelay(str(d_path)).resolve(d_fields, d_cap) is None


@pytest.mark.asyncio
async def test_az_login_relay_boundary_token_lengths_missing_tenant_offset_iso_and_expiry_during_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy_path, fields, cap = _write_policy(tmp_path)
    future_expiry = int(time.time()) + 1800

    # 16,384 ASCII bytes passes; 16,385 fails.
    for length, should_pass in ((16384, True), (16385, False)):
        tok = "x" * length

        async def sized(
            self: AzLoginSource, action: str, req: dict[str, str], *, timeout: float = 30.0,
            _tok: str = tok,
        ) -> str:
            return (
                f"protocol=https\nhost={RESOURCE}\ntoken={_tok}\n"
                f"tenant={TENANT}\nexpires_on={future_expiry}\n\n"
            )

        monkeypatch.setattr(AzLoginSource, "resolve", sized)
        res = await AccountRelay(str(policy_path)).resolve(fields, cap)
        assert (res is not None) is should_pass

    # Missing tenant line rejected.
    async def no_tenant(
        self: AzLoginSource, action: str, req: dict[str, str], *, timeout: float = 30.0,
    ) -> str:
        return f"protocol=https\nhost={RESOURCE}\ntoken={LONG_TOKEN}\nexpires_on={future_expiry}\n\n"

    monkeypatch.setattr(AzLoginSource, "resolve", no_tenant)
    assert await AccountRelay(str(policy_path)).resolve(fields, cap) is None

    # Explicit timezone-offset ISO expiry accepted.
    async def iso_offset(
        self: AzLoginSource, action: str, req: dict[str, str], *, timeout: float = 30.0,
    ) -> str:
        return (
            f"protocol=https\nhost={RESOURCE}\ntoken={LONG_TOKEN}\n"
            f"tenant={TENANT}\nexpires_on=2035-01-01T12:00:00+02:00\n\n"
        )

    monkeypatch.setattr(AzLoginSource, "resolve", iso_offset)
    iso_res = await AccountRelay(str(policy_path)).resolve(fields, cap)
    assert iso_res is not None and _parse_kv(iso_res)["expires_on"].isdigit()

    # Token expiring during async verifier fails closed.
    now = time.time()
    clock = [now]
    monkeypatch.setattr("credential_relay.account_relay.time.time", lambda: clock[0])

    async def near_expiry(
        self: AzLoginSource, action: str, req: dict[str, str], *, timeout: float = 30.0,
    ) -> str:
        return (
            f"protocol=https\nhost={RESOURCE}\ntoken={LONG_TOKEN}\n"
            f"tenant={TENANT}\nexpires_on={int(now) + 2}\n\n"
        )

    async def slow_verify(_tok: str, _cfg: dict[str, Any]) -> bool:
        clock[0] = now + 5
        return True

    monkeypatch.setattr(AzLoginSource, "resolve", near_expiry)
    assert await AccountRelay(str(policy_path), azure_account_verifier=slow_verify).resolve(fields, cap) is None


@pytest.mark.asyncio
async def test_account_relay_reuses_bounded_az_login_source_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy_path, fields, cap = _write_policy(tmp_path)
    future_expiry = int(time.time()) + 3600
    seen_sources: list[AzLoginSource] = []

    async def recording_resolve(
        self: AzLoginSource, action: str, req: dict[str, str], *, timeout: float = 30.0,
    ) -> str:
        seen_sources.append(self)
        return (
            f"protocol=https\nhost={RESOURCE}\ntoken={LONG_TOKEN}\n"
            f"tenant={TENANT}\nexpires_on={future_expiry}\n\n"
        )

    monkeypatch.setattr(AzLoginSource, "resolve", recording_resolve)
    relay = AccountRelay(str(policy_path))
    first = await relay.resolve(fields, cap)
    second = await relay.resolve(fields, cap)
    assert first is not None and second is not None
    assert len(seen_sources) == 2 and seen_sources[0] is seen_sources[1]

    # Bound eviction caps retained AzLoginSource instances.
    for index in range(70):
        relay._az_source_for(f"https://example-{index}.invalid")
    assert len(relay._az_sources) == 64


@pytest.mark.asyncio
async def test_az_login_source_cache_preserves_offset_iso_expiry_through_relay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 2035-01-01T12:00:00+02:00 == 2035-01-01T10:00:00Z (epoch 2051258400).
    actual_expiry_utc = 2051258400.0
    clock = [actual_expiry_utc - 600.0]  # 10 minutes before actual UTC expiry
    monkeypatch.setattr(time, "time", lambda: clock[0])
    policy_path, fields, cap = _write_policy(tmp_path)

    fetch_count = 0

    async def fake_run(
        self: AzLoginSource,
        resource: str = "",
        *,
        scope: str = "",
        tenant: str = "",
        timeout: float = 30.0,
    ) -> tuple[dict[str, Any], str]:
        nonlocal fetch_count
        fetch_count += 1
        expires_on = "2035-01-01T12:00:00+02:00" if fetch_count == 1 else str(int(actual_expiry_utc) + 7200)
        tok = f"{LONG_TOKEN}-{fetch_count}"
        raw = (
            f"protocol=https\nhost={resource}\ntoken={tok}\n"
            f"tenant={tenant}\nexpires_on={expires_on}\n\n"
        )
        return {"expiresOn": expires_on, "tenant": tenant, "accessToken": tok}, raw

    monkeypatch.setattr(AzLoginSource, "_run_az_get_token", fake_run)
    relay = AccountRelay(str(policy_path))
    first = await relay.resolve(fields, cap)
    assert first is not None and fetch_count == 1
    # Still within valid window -> hits cache without re-running az CLI.
    second = await relay.resolve(fields, cap)
    assert second is not None and fetch_count == 1
    # Advance 1 minute past actual UTC expiry (would still look valid if +02:00 were clobbered to UTC).
    clock[0] = actual_expiry_utc + 60.0
    third = await relay.resolve(fields, cap)
    assert third is not None and fetch_count == 2
    assert f"{LONG_TOKEN}-2" in third

