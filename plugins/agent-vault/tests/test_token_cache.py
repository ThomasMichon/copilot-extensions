"""Tests for ``agent-vault`` cross-process short-lived provider token caching."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from agent_vault import cli, token_cache, token_cache_cli
from agent_vault.token_cache import (
    DEFAULT_MAX_TTL_S,
    TOKEN_CACHE_DIR_ENV,
    TOKEN_CACHE_DISABLE_ENV,
    TokenCacheStore,
    handle_service_request,
    parse_az_token_json,
)


def test_token_cache_persists_across_store_instances_and_respects_profile_and_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "tokcache"
    az_dir = tmp_path / "az"
    az_dir.mkdir()
    profile = az_dir / "azureProfile.json"
    profile.write_text('{"subscriptions":[{"id":"sub-a"}]}', encoding="utf-8")
    monkeypatch.setenv("AZURE_CONFIG_DIR", str(az_dir))
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)

    now = 1_800_000_000.0
    mint_calls: list[str] = []

    def fake_mint(resource: str, *, now: float, **_kwargs: Any) -> tuple[str | None, float, str]:
        mint_calls.append(resource)
        return f"tok-{len(mint_calls)}", now + 600.0, ""

    monkeypatch.setattr(token_cache, "_mint_az_access_token", fake_mint)

    store_a = TokenCacheStore(cache_dir=cache_dir)
    r1 = store_a.get_or_mint("az", "499b84ac-1321-427f-aa17-267ca6975798", now=now)
    assert r1["ok"] is True
    assert r1["cached"] is False
    assert r1["access_token"] == "tok-1"
    assert len(mint_calls) == 1

    # Fresh store instance (simulating another process) hits the protected on-disk cache.
    store_b = TokenCacheStore(cache_dir=cache_dir)
    r2 = store_b.get_or_mint("az", "499b84ac-1321-427f-aa17-267ca6975798", now=now + 10.0)
    assert r2["ok"] is True
    assert r2["cached"] is True
    assert r2["access_token"] == "tok-1"
    assert len(mint_calls) == 1

    # Mutating azureProfile.json changes the profile fingerprint and forces a fresh mint.
    profile.write_text('{"subscriptions":[{"id":"sub-b-changed-size"}]}', encoding="utf-8")
    r3 = store_b.get_or_mint("az", "499b84ac-1321-427f-aa17-267ca6975798", now=now + 20.0)
    assert r3["ok"] is True
    assert r3["cached"] is False
    assert r3["access_token"] == "tok-2"
    assert len(mint_calls) == 2

    # Invalidation clears both memory and disk.
    assert store_b.invalidate("az", "499b84ac-1321-427f-aa17-267ca6975798") is True
    assert store_b.get("az", "499b84ac-1321-427f-aa17-267ca6975798", now=now + 25.0) is None


def test_token_cache_single_flight_coalesces_concurrent_callers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "sf"
    az_dir = tmp_path / "az"
    az_dir.mkdir()
    monkeypatch.setenv("AZURE_CONFIG_DIR", str(az_dir))
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)

    entered = threading.Event()
    release = threading.Event()
    mint_count = 0

    def slow_mint(resource: str, *, now: float, **_kwargs: Any) -> tuple[str | None, float, str]:
        nonlocal mint_count
        mint_count += 1
        entered.set()
        release.wait(timeout=5.0)
        return "coalesced-token", now + 600.0, ""

    monkeypatch.setattr(token_cache, "_mint_az_access_token", slow_mint)
    store = TokenCacheStore(cache_dir=cache_dir)
    results: list[dict[str, Any]] = []

    def worker() -> None:
        results.append(store.get_or_mint("az", "res-sf"))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    assert entered.wait(timeout=5.0)
    time.sleep(0.05)
    release.set()
    for t in threads:
        t.join(timeout=5.0)

    assert len(results) == 4
    assert mint_count == 1
    assert all(r["ok"] and r["access_token"] == "coalesced-token" for r in results)
    assert sum(1 for r in results if r["cached"]) == 3


def test_service_request_and_cli_token_cache_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    cache_dir = tmp_path / "svc-tok"
    monkeypatch.setenv(TOKEN_CACHE_DIR_ENV, str(cache_dir))
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)

    store = TokenCacheStore(cache_dir=cache_dir)
    put_res = handle_service_request(
        store,
        {
            "action": "token-cache",
            "op": "put",
            "provider": "custom",
            "resource": "https://api.example.com",
            "access_token": "secret-bearer-123",
            "ttl_seconds": 3600.0,
        },
    )
    assert put_res["ok"] is True
    assert put_res["valid_until"] <= time.time() + DEFAULT_MAX_TTL_S + 2.0

    # CLI get falls back to protected disk cache when service is unreachable and returns cached token.
    monkeypatch.setattr(token_cache_cli, "_try_service", lambda *_a, **_k: None)
    rc = cli._main([
        "token-cache", "get", "--provider", "custom", "--resource", "https://api.example.com", "--json",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["cached"] is True
    assert out["access_token"] == "secret-bearer-123"
    assert out["transport"] == "disk"

    # CLI invalidate clears the entry.
    rc_inv = cli._main([
        "token-cache", "invalidate", "--provider", "custom", "--resource", "https://api.example.com", "--json",
    ])
    assert rc_inv == 0
    inv_out = json.loads(capsys.readouterr().out)
    assert inv_out["ok"] is True and inv_out["removed"] is True

    # Separate subprocess confirms empty cache after invalidation.
    env = dict(os.environ)
    env[TOKEN_CACHE_DIR_ENV] = str(cache_dir)
    proc = subprocess.run(
        [
            sys.executable, "-c",
            "import json; from agent_vault.token_cache_cli import acquire_token; "
            "print(json.dumps(acquire_token('custom', 'https://api.example.com', use_service=False)))",
        ],
        capture_output=True, text=True, check=False, env=env,
    )
    assert proc.returncode == 0
    sub_out = json.loads(proc.stdout)
    assert sub_out["ok"] is False


def test_parse_az_token_json_caps_ttl_and_applies_margin() -> None:
    now = 1_800_000_000.0
    tok, valid = parse_az_token_json(
        json.dumps({"accessToken": "abc.def.ghi", "expires_on": int(now + 3600)}),
        now=now,
    )
    assert tok == "abc.def.ghi"
    assert valid == pytest.approx(now + DEFAULT_MAX_TTL_S)


def test_unambiguous_keys_nan_rejection_jwt_cap_and_persistence_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64

    cache_dir = tmp_path / "strict-tok"
    monkeypatch.setenv(TOKEN_CACHE_DIR_ENV, str(cache_dir))
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    store = TokenCacheStore(cache_dir=cache_dir)
    now = 1_800_000_000.0

    # Unambiguous key serialization: ("p", "q|r") must never collide with ("p|q", "r").
    assert store.put("p", "q|r", "tok-a", now + 600.0, profile_fp="", now=now) is not None
    assert store.put("p|q", "r", "tok-b", now + 600.0, profile_fp="", now=now) is not None
    hit_a = store.get("p", "q|r", profile_fp="", now=now + 1.0)
    hit_b = store.get("p|q", "r", profile_fp="", now=now + 1.0)
    assert hit_a is not None and hit_a[0] == "tok-a"
    assert hit_b is not None and hit_b[0] == "tok-b"

    # Non-finite deadlines/TTLs are rejected fail-closed.
    assert store.put("p", "nan-res", "tok", float("nan"), profile_fp="", now=now) is None
    assert store.put("p", "inf-res", "tok", float("inf"), profile_fp="", now=now) is None
    bad_ttl = token_cache_cli.store_token(
        "p", "nan-res", "tok", ttl_seconds=float("nan"), use_service=False, cache_dir=cache_dir,
    )
    assert bad_ttl["ok"] is False

    # JWT exp claim caps put() deadline even when caller specifies a larger TTL.
    hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').decode("ascii").rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps({"exp": int(now + 400)}).encode("utf-8")).decode("ascii").rstrip("=")
    jwt_tok = f"{hdr}.{body}.sig"
    stored_jwt = store.put("custom", "jwt-res", jwt_tok, now + 900.0, profile_fp="", now=now)
    assert stored_jwt is not None
    assert stored_jwt == pytest.approx(now + 100.0)  # exp(400) - margin(300)

    # Disk-only put fails closed when atomic persistence fails.
    monkeypatch.setattr(token_cache, "_atomic_write_private", lambda *_a, **_k: False)
    failed_put = token_cache_cli.store_token(
        "custom", "unwritable", "tok-x", ttl_seconds=120.0, use_service=False, cache_dir=cache_dir,
    )
    assert failed_put["ok"] is False


def test_invalidation_prevents_in_flight_republication_and_profile_mismatch_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "race-tok"
    az_a = tmp_path / "az-a"
    az_b = tmp_path / "az-b"
    az_a.mkdir()
    az_b.mkdir()
    (az_a / "azureProfile.json").write_text('{"id":"a"}', encoding="utf-8")
    (az_b / "azureProfile.json").write_text('{"id":"b-different"}', encoding="utf-8")
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)

    # Service refuses to mint when caller's profile_fp does not match az_dir fingerprint.
    store = TokenCacheStore(cache_dir=cache_dir)
    fp_b = token_cache.azure_profile_fingerprint(az_b)
    mismatch = handle_service_request(
        store,
        {
            "action": "token-cache",
            "op": "get",
            "provider": "az",
            "resource": "res-profile",
            "profile_fp": fp_b,
            "az_config_dir": str(az_a),
        },
    )
    assert mismatch["ok"] is False and mismatch["code"] == "az_profile_mismatch"

    # In-flight invalidation during mint prevents republishing the invalidated token.
    def mint_and_invalidate(resource: str, *, now: float, **_kw: Any) -> tuple[str | None, float, str]:
        store.invalidate("az", resource, az_dir=az_a)
        return "stale-after-invalidate", now + 600.0, ""

    monkeypatch.setattr(token_cache, "_mint_az_access_token", mint_and_invalidate)
    res = store.get_or_mint("az", "res-race", az_dir=az_a)
    assert res["ok"] is True
    assert store.get("az", "res-race", az_dir=az_a) is None

