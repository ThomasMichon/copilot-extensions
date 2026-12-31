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

from agent_vault import cli, config, token_cache, token_cache_cli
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

    # CLI get falls back to protected disk cache when service is unreachable.
    monkeypatch.setattr(token_cache_cli, "_try_service", lambda *_a, **_k: None)
    rc = cli._main([
        "token-cache",
        "get",
        "--provider",
        "custom",
        "--resource",
        "https://api.example.com",
        "--json",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["cached"] is True
    assert out["access_token"] == "secret-bearer-123"
    assert out["transport"] == "disk"

    # CLI invalidate clears the entry.
    rc_inv = cli._main([
        "token-cache",
        "invalidate",
        "--provider",
        "custom",
        "--resource",
        "https://api.example.com",
        "--json",
    ])
    assert rc_inv == 0
    inv_out = json.loads(capsys.readouterr().out)
    assert inv_out["ok"] is True and inv_out["removed"] is True

    # Separate subprocess confirms empty cache after invalidation.
    env = dict(os.environ)
    env[TOKEN_CACHE_DIR_ENV] = str(cache_dir)
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json; from agent_vault.token_cache_cli import acquire_token; "
            "print(json.dumps("
            "acquire_token('custom', 'https://api.example.com', use_service=False)))",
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
    raw_body = json.dumps({"exp": int(now + 400)}).encode("utf-8")
    body = base64.urlsafe_b64encode(raw_body).decode("ascii").rstrip("=")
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
    def mint_and_invalidate(
        resource: str, *, now: float, **_kw: Any,
    ) -> tuple[str | None, float, str]:
        store.invalidate("az", resource, az_dir=az_a)
        return "stale-after-invalidate", now + 600.0, ""

    monkeypatch.setattr(token_cache, "_mint_az_access_token", mint_and_invalidate)
    res = store.get_or_mint("az", "res-race", az_dir=az_a)
    assert res["ok"] is True
    assert store.get("az", "res-race", az_dir=az_a) is None


def test_overlapping_and_out_of_order_invalidators_serialize_monotonic_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "rev-lock-tok"
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    now = 1_800_000_000.0

    # 1) Overlapping & delayed invalidators across stores serialize under the per-key lock.
    orig_write = token_cache._atomic_write_private
    first_entered = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    written_revs: list[int] = []
    write_guard = threading.Lock()

    def delayed_first_rev_write(path: Path, blob: bytes) -> bool:
        if path.suffix == ".rev":
            rev_val = int(blob.decode("ascii"))
            with write_guard:
                is_first = not first_entered.is_set()
                if is_first:
                    first_entered.set()
            if is_first:
                release_first.wait(timeout=5.0)
            ok = orig_write(path, blob)
            with write_guard:
                written_revs.append(rev_val)
            return ok
        return orig_write(path, blob)

    store_1 = TokenCacheStore(cache_dir=cache_dir)
    store_2 = TokenCacheStore(cache_dir=cache_dir)
    store_3 = TokenCacheStore(cache_dir=cache_dir)
    assert (
        store_1.put("custom", "res-ser", "tok-0", now + 600.0, profile_fp="", now=now)
        is not None
    )

    # Install delayed writer after initial put (which persisted rev=1) so the 3 concurrent
    # invalidators serialize cleanly through revisions [2, 3, 4].
    monkeypatch.setattr(token_cache, "_atomic_write_private", delayed_first_rev_write)

    errors: list[str] = []

    def run_inv(st: TokenCacheStore, mark_started: threading.Event | None = None) -> None:
        if mark_started is not None:
            mark_started.set()
        _rem, err = st.invalidate_with_status("custom", "res-ser", profile_fp="")
        if err:
            errors.append(err)

    t1 = threading.Thread(target=run_inv, args=(store_1,))
    t1.start()
    assert first_entered.wait(timeout=5.0)

    t2 = threading.Thread(target=run_inv, args=(store_2, second_started))
    t3 = threading.Thread(target=run_inv, args=(store_3,))
    t2.start()
    assert second_started.wait(timeout=5.0)
    t3.start()
    # Give t2/t3 time to contend on the per-key lock while t1 pauses inside its write.
    time.sleep(0.08)
    assert written_revs == []
    release_first.set()

    for t in (t1, t2, t3):
        t.join(timeout=5.0)

    assert errors == []
    assert written_revs == [2, 3, 4]
    key = token_cache._cache_key("custom", "res-ser", "")
    assert store_1._read_disk_rev(key) == 4

    # An in-flight mint started before the latest invalidation cannot pass expected_gen.
    assert (
        store_2.put(
            "custom", "res-ser", "stale-mint", now + 600.0,
            profile_fp="", now=now, expected_gen=2,
        )
        is None
    )
    assert (
        store_2.put(
            "custom", "res-ser", "stale-mint-2", now + 600.0,
            profile_fp="", now=now, expected_gen=3,
        )
        is None
    )
    assert store_2.get("custom", "res-ser", profile_fp="", now=now + 1.0) is None

    # 2) Separate OS processes invalidating concurrently also serialize without losing increments.
    monkeypatch.setattr(token_cache, "_atomic_write_private", orig_write)
    env = dict(os.environ)
    env[TOKEN_CACHE_DIR_ENV] = str(cache_dir)
    script = (
        "import sys; from pathlib import Path; "
        "from agent_vault.token_cache import TokenCacheStore; "
        "st = TokenCacheStore(cache_dir=Path(sys.argv[1])); "
        "_rem, err = st.invalidate_with_status('custom', 'res-ser', profile_fp=''); "
        "sys.exit(0 if not err else 2)"
    )
    procs = [
        subprocess.Popen(  # noqa: S603
            [sys.executable, "-c", script, str(cache_dir)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        for _ in range(4)
    ]
    for proc in procs:
        _out, _err = proc.communicate(timeout=15.0)
        assert proc.returncode == 0
    assert store_1._read_disk_rev(key) == 8


def test_invalidation_reports_error_when_rev_persistence_fails_despite_token_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "rev-fail-tok"
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    now = 1_800_000_000.0

    store_a = TokenCacheStore(cache_dir=cache_dir)
    store_b = TokenCacheStore(cache_dir=cache_dir)
    assert (
        store_a.put("custom", "res-full", "tok-live", now + 600.0, profile_fp="", now=now)
        is not None
    )
    # Warm store_b's in-memory cache to mirror another resident store.
    assert store_b.get("custom", "res-full", profile_fp="", now=now + 1.0) is not None

    key = token_cache._cache_key("custom", "res-full", "")
    entry_path = store_a._entry_path(key)
    assert entry_path.exists()

    orig_write = token_cache._atomic_write_private

    def fail_rev_write(path: Path, blob: bytes) -> bool:
        if path.suffix == ".rev":
            return False
        return orig_write(path, blob)

    monkeypatch.setattr(token_cache, "_atomic_write_private", fail_rev_write)

    # Token file deletion succeeds, but .rev persistence fails -> must report failure!
    removed, err = store_a.invalidate_with_status("custom", "res-full", profile_fp="")
    assert removed is True
    assert not entry_path.exists()
    assert "tombstone" in err

    # Re-seed with healthy writes, then fail .rev writes during each invalidation check.
    monkeypatch.setattr(token_cache, "_atomic_write_private", orig_write)
    assert (
        store_a.put("custom", "res-full", "tok-live-2", now + 600.0, profile_fp="", now=now)
        is not None
    )
    monkeypatch.setattr(token_cache, "_atomic_write_private", fail_rev_write)
    assert store_a.invalidate("custom", "res-full", profile_fp="") is False
    assert not entry_path.exists()

    monkeypatch.setattr(token_cache, "_atomic_write_private", orig_write)
    assert (
        store_a.put("custom", "res-full", "tok-live-3", now + 600.0, profile_fp="", now=now)
        is not None
    )
    monkeypatch.setattr(token_cache, "_atomic_write_private", fail_rev_write)
    svc_res = handle_service_request(
        store_a,
        {
            "action": "token-cache",
            "op": "invalidate",
            "provider": "custom",
            "resource": "res-full",
            "profile_fp": "",
        },
    )
    assert svc_res["ok"] is False
    assert svc_res["removed"] is True
    assert "tombstone" in str(svc_res["error"])

    monkeypatch.setattr(token_cache, "_atomic_write_private", orig_write)
    assert (
        store_a.put("custom", "res-full", "tok-live-4", now + 600.0, profile_fp="", now=now)
        is not None
    )
    monkeypatch.setattr(token_cache, "_atomic_write_private", fail_rev_write)
    cli_res = token_cache_cli.invalidate_token(
        "custom", "res-full", use_service=False, cache_dir=cache_dir,
    )
    assert cli_res["ok"] is False
    assert cli_res["removed"] is True
    assert "tombstone" in str(cli_res["error"])


def _make_jwt(exp: object) -> str:
    import base64

    hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').decode("ascii").rstrip("=")
    raw_body = json.dumps({"exp": exp}).encode("utf-8")
    body = base64.urlsafe_b64encode(raw_body).decode("ascii").rstrip("=")
    return f"{hdr}.{body}.sig"


def test_expiry_caps_both_sources_and_rejects_expired_or_non_finite_mint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_800_000_000.0
    # expires_on in future while JWT exp in past -> rejected.
    tok, valid = parse_az_token_json(
        json.dumps({"accessToken": _make_jwt(int(now - 10)), "expires_on": int(now + 3600)}),
        now=now,
    )
    assert tok is None and valid == 0.0

    # JWT exp in future while expires_on in past -> rejected.
    tok, valid = parse_az_token_json(
        json.dumps({"accessToken": _make_jwt(int(now + 3600)), "expires_on": int(now - 10)}),
        now=now,
    )
    assert tok is None and valid == 0.0

    # Both future -> capped by min(expires_on, jwt_exp) - margin.
    tok, valid = parse_az_token_json(
        json.dumps({"accessToken": _make_jwt(int(now + 500)), "expires_on": int(now + 3600)}),
        now=now,
    )
    assert tok is not None and valid == pytest.approx(now + 200.0)

    tok, valid = parse_az_token_json(
        json.dumps({"accessToken": _make_jwt(int(now + 3600)), "expires_on": int(now + 500)}),
        now=now,
    )
    assert tok is not None and valid == pytest.approx(now + 200.0)

    # get_or_mint rejects expired or non-finite minted deadlines even when cache is disabled.
    cache_dir = tmp_path / "exp-mint"
    az_dir = tmp_path / "az"
    az_dir.mkdir()
    monkeypatch.setenv(TOKEN_CACHE_DISABLE_ENV, "1")
    store = TokenCacheStore(cache_dir=cache_dir)

    for bad_deadline in (float("nan"), float("inf"), now - 5.0):
        monkeypatch.setattr(
            token_cache,
            "_mint_az_access_token",
            lambda _r, *, now, dl=bad_deadline, **_kw: ("tok-bad", dl, ""),
        )
        res = store.get_or_mint("az", "res-bad", az_dir=az_dir, now=now)
        assert res["ok"] is False

    # Published get_or_mint returns rev & rev_path; unpublished (invalidated mid-mint) omits them.
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(
        token_cache,
        "_mint_az_access_token",
        lambda _r, *, now, **_kw: ("tok-ok", now + 600.0, ""),
    )
    pub = store.get_or_mint("az", "res-pub", az_dir=az_dir, now=now)
    assert pub["ok"] is True and pub["rev"] == 1 and Path(pub["rev_path"]).is_absolute()
    assert Path(pub["rev_path"]).read_text(encoding="utf-8").strip() == "1"

    hit = store.get_or_mint("az", "res-pub", az_dir=az_dir, now=now + 1.0)
    assert hit["ok"] is True and hit["cached"] is True and hit["rev"] == 1

    def mint_with_race(resource: str, *, now: float, **_kw: Any) -> tuple[str | None, float, str]:
        store.invalidate("az", resource, az_dir=az_dir)
        return "tok-unpub", now + 600.0, ""

    monkeypatch.setattr(token_cache, "_mint_az_access_token", mint_with_race)
    unpub = store.get_or_mint("az", "res-unpub", az_dir=az_dir, now=now)
    assert unpub["ok"] is True
    assert "rev" not in unpub and "rev_path" not in unpub


def test_env_cache_dir_override_bypasses_service_ipc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "env-override"
    monkeypatch.setenv(TOKEN_CACHE_DIR_ENV, str(cache_dir))
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)

    def fail_ipc(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("must bypass service IPC when AGENT_VAULT_TOKEN_CACHE_DIR is set")

    monkeypatch.setattr(token_cache_cli, "_try_service", fail_ipc)

    put_res = token_cache_cli.store_token("custom", "res-env", "env-tok", ttl_seconds=300.0)
    assert put_res["ok"] is True and put_res["transport"] == "disk"

    get_res = token_cache_cli.acquire_token("custom", "res-env")
    assert get_res["ok"] is True and get_res["transport"] == "disk"
    assert get_res["access_token"] == "env-tok"

    inv_res = token_cache_cli.invalidate_token("custom", "res-env")
    assert inv_res["ok"] is True and inv_res["removed"] is True


def test_service_transition_and_ipc_timeout_fall_back_to_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "vault-home"
    disk_dir = home / "token-cache"
    from agent_vault import config as vault_config

    monkeypatch.delenv(TOKEN_CACHE_DIR_ENV, raising=False)
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(vault_config, "home_dir", lambda: home)
    monkeypatch.setattr(token_cache_cli, "_service_ipc_supported", lambda: True)

    seeded = TokenCacheStore(cache_dir=disk_dir)
    assert seeded.put("custom", "res-fb", "seeded-disk-tok", time.time() + 600.0, profile_fp="")

    # 1) service_transition falls back cleanly to seeded disk cache.
    monkeypatch.setattr(
        cli,
        "send_command",
        lambda *_a, **_k: {"ok": False, "error": "service_transition", "retryable": True},
    )
    r_trans = token_cache_cli.acquire_token("custom", "res-fb")
    assert r_trans["ok"] is True
    assert r_trans["transport"] == "disk"
    assert r_trans["access_token"] == "seeded-disk-tok"

    # 2) IPC TimeoutError falls back cleanly to seeded disk cache.
    seen_timeouts: list[float] = []

    def timeout_ipc(_req: dict[str, Any], *, timeout: float = 0.0, **_kw: Any) -> dict[str, Any]:
        seen_timeouts.append(timeout)
        raise TimeoutError("daemon IPC timed out")

    monkeypatch.setattr(cli, "send_command", timeout_ipc)
    r_timeout = token_cache_cli.acquire_token("custom", "res-fb", ipc_timeout=3.5)
    assert r_timeout["ok"] is True
    assert r_timeout["transport"] == "disk"
    assert r_timeout["access_token"] == "seeded-disk-tok"
    assert seen_timeouts == [3.5]

    # 3) Genuine non-retryable provider error from service is preserved (not masked by fallback).
    monkeypatch.setattr(
        cli,
        "send_command",
        lambda *_a, **_k: {"ok": False, "error": "az account get-access-token failed: AADSTS"},
    )
    r_err = token_cache_cli.acquire_token("custom", "res-fb")
    assert r_err["ok"] is False
    assert r_err["transport"] == "service"
    assert "AADSTS" in str(r_err["error"])


def test_cold_mint_ipc_timeout_budget_and_default_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert token_cache_cli.SERVICE_IPC_TIMEOUT_S >= 30.0
    assert token_cache_cli.SERVICE_IPC_TIMEOUT_S > token_cache.DEFAULT_MINT_TIMEOUT_S
    assert token_cache_cli.SERVICE_PUT_IPC_TIMEOUT_S == 5.0
    assert token_cache_cli.SERVICE_INVALIDATE_TIMEOUT_S == 2.0

    monkeypatch.delenv(TOKEN_CACHE_DIR_ENV, raising=False)
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(token_cache_cli, "_service_ipc_supported", lambda: True)
    az_dir = tmp_path / "az"
    az_dir.mkdir()
    monkeypatch.setenv("AZURE_CONFIG_DIR", str(az_dir))

    recorded: list[tuple[str, float]] = []

    def fake_send(req: dict[str, Any], *, timeout: float = 0.0, **_kw: Any) -> dict[str, Any]:
        op = str(req.get("op") or "")
        recorded.append((op, timeout))
        if op == "get":
            return {
                "ok": True,
                "provider": "az",
                "resource": "res-cold",
                "access_token": "cold-minted-tok",
                "valid_until": time.time() + 600.0,
                "cached": False,
            }
        return {
            "ok": True,
            "provider": "custom",
            "resource": "res-put",
            "valid_until": time.time() + 300.0,
        }

    monkeypatch.setattr(cli, "send_command", fake_send)
    res_get = token_cache_cli.acquire_token("az", "res-cold")
    assert res_get["ok"] is True and res_get["transport"] == "service"
    assert res_get["access_token"] == "cold-minted-tok"

    res_put = token_cache_cli.store_token("custom", "res-put", "tok-p", ttl_seconds=300.0)
    assert res_put["ok"] is True and res_put["transport"] == "service"
    assert recorded == [("get", 30.0), ("put", 5.0)]


def test_put_replacement_advances_rev_so_other_stores_reload_new_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "put-rev"
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    now = 1_800_000_000.0

    store_1 = TokenCacheStore(cache_dir=cache_dir)
    store_2 = TokenCacheStore(cache_dir=cache_dir)

    assert (
        store_1.put("custom", "res-rep", "token-A", now + 600.0, profile_fp="", now=now)
        is not None
    )
    # Warm store_1's in-memory entry with token-A (rev=1).
    hit_1 = store_1.get("custom", "res-rep", profile_fp="", now=now + 1.0)
    assert hit_1 is not None and hit_1[0] == "token-A"

    # store_2 replaces the entry with token-B -> must advance .rev on disk to 2.
    assert (
        store_2.put("custom", "res-rep", "token-B", now + 600.0, profile_fp="", now=now + 2.0)
        is not None
    )
    key = token_cache._cache_key("custom", "res-rep", "")
    assert store_2._read_disk_rev(key) == 2

    # store_1 must observe rev=2 != mem_rev=1 and reload token-B (NOT stale token-A).
    hit_2 = store_1.get("custom", "res-rep", profile_fp="", now=now + 3.0)
    assert hit_2 is not None and hit_2[0] == "token-B"

    # get_or_mint on a force-refreshed az token also returns the incremented rev.
    az_dir = tmp_path / "az-rep"
    az_dir.mkdir()
    tokens = ["az-A", "az-B"]
    monkeypatch.setattr(
        token_cache,
        "_mint_az_access_token",
        lambda _r, *, now, **_kw: (tokens.pop(0), now + 600.0, ""),
    )
    r1 = store_1.get_or_mint("az", "res-az-rep", az_dir=az_dir, now=now)
    assert r1["ok"] is True and r1["access_token"] == "az-A" and r1["rev"] == 1
    r2 = store_2.get_or_mint("az", "res-az-rep", force_refresh=True, az_dir=az_dir, now=now + 5.0)
    assert r2["ok"] is True and r2["access_token"] == "az-B" and r2["rev"] == 2
    r3 = store_1.get_or_mint("az", "res-az-rep", az_dir=az_dir, now=now + 6.0)
    assert r3["ok"] is True and r3["access_token"] == "az-B" and r3["rev"] == 2


def test_failed_publication_does_not_cache_in_resident_memory_or_bypass_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "fail-pub"
    az_dir = tmp_path / "az-fail"
    az_dir.mkdir()
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    now = 1_800_000_000.0

    store_1 = TokenCacheStore(cache_dir=cache_dir)
    store_2 = TokenCacheStore(cache_dir=cache_dir)

    # 1) Encryption failure must NOT cache in store_1 memory and must omit rev/rev_path.
    orig_encode = token_cache._encode_payload
    monkeypatch.setattr(
        token_cache,
        "_encode_payload",
        lambda _p: (_ for _ in ()).throw(RuntimeError("dpapi unavailable")),
    )
    assert store_1.put("custom", "res-enc", "tok-enc", now + 600.0, profile_fp="", now=now) is None
    assert store_1.get("custom", "res-enc", profile_fp="", now=now + 1.0) is None

    monkeypatch.setattr(
        token_cache,
        "_mint_az_access_token",
        lambda _r, *, now, **_kw: ("az-enc-fail", now + 600.0, ""),
    )
    r_enc = store_1.get_or_mint("az", "res-az-enc", az_dir=az_dir, now=now)
    assert r_enc["ok"] is True and r_enc["access_token"] == "az-enc-fail"
    assert "rev" not in r_enc and "rev_path" not in r_enc
    assert store_1.get("az", "res-az-enc", az_dir=az_dir, now=now + 1.0) is None
    # store_2 invalidation succeeds and store_1 still has no stale in-memory entry.
    store_2.invalidate("az", "res-az-enc", az_dir=az_dir)
    assert store_1.get("az", "res-az-enc", az_dir=az_dir, now=now + 2.0) is None

    # 2) Token-file write failure must NOT cache in store_1 memory and must omit rev/rev_path.
    monkeypatch.setattr(token_cache, "_encode_payload", orig_encode)
    orig_write = token_cache._atomic_write_private

    def fail_token_write(path: Path, blob: bytes) -> bool:
        if path.suffix != ".rev":
            return False
        return orig_write(path, blob)

    monkeypatch.setattr(token_cache, "_atomic_write_private", fail_token_write)
    assert store_1.put("custom", "res-io", "tok-io", now + 600.0, profile_fp="", now=now) is None
    assert store_1.get("custom", "res-io", profile_fp="", now=now + 1.0) is None

    monkeypatch.setattr(
        token_cache,
        "_mint_az_access_token",
        lambda _r, *, now, **_kw: ("az-io-fail", now + 600.0, ""),
    )
    r_io = store_1.get_or_mint("az", "res-az-io", az_dir=az_dir, now=now)
    assert r_io["ok"] is True and r_io["access_token"] == "az-io-fail"
    assert "rev" not in r_io and "rev_path" not in r_io
    assert store_1.get("az", "res-az-io", az_dir=az_dir, now=now + 1.0) is None
    store_2.invalidate("az", "res-az-io", az_dir=az_dir)
    assert store_1.get("az", "res-az-io", az_dir=az_dir, now=now + 2.0) is None


def test_token_cache_refused_over_loopback_tcp_and_cli_falls_back_to_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "vault-home-tcp"
    disk_dir = home / "token-cache"
    monkeypatch.delenv(TOKEN_CACHE_DIR_ENV, raising=False)
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(config, "home_dir", lambda: home)

    store = TokenCacheStore(cache_dir=disk_dir)
    now = time.time()
    assert store.put("custom", "res-tcp", "secret-tok", now + 600.0, profile_fp="", now=now)

    # Loopback TCP, default-DACL Windows named pipe, and unknown transports are all refused.
    for bad_transport in ("tcp", "pipe", "unknown"):
        for req in (
            {"action": "token-cache", "op": "get", "provider": "custom", "resource": "res-tcp"},
            {
                "action": "token-cache",
                "op": "put",
                "provider": "custom",
                "resource": "res-tcp",
                "access_token": "attacker-tok",
            },
            {
                "action": "token-cache",
                "op": "invalidate",
                "provider": "custom",
                "resource": "res-tcp",
            },
        ):
            resp = handle_service_request(store, req, transport=bad_transport)
            assert resp["ok"] is False
            assert resp["error"] == "token_cache_requires_owner_ipc"
            assert resp["retryable"] is True

    # Seeded token remains intact after refused TCP/pipe put/invalidate attempts.
    hit_after = store.get("custom", "res-tcp", profile_fp="", now=now + 1.0)
    assert hit_after is not None and hit_after[0] == "secret-tok"

    # VaultService.handle_request passes transport through and refuses TCP and named pipe.
    from agent_vault.service import VaultService

    svc = VaultService()
    svc._token_cache = store
    for refused in ("tcp", "pipe"):
        svc_refused = svc.handle_request(
            {"action": "token-cache", "op": "get", "provider": "custom", "resource": "res-tcp"},
            peer="127.0.0.1:54321",
            transport=refused,
        )
        assert (
            svc_refused["ok"] is False
            and svc_refused["error"] == "token_cache_requires_owner_ipc"
        )

    # Only owner-gated 0600 AF_UNIX transport is admitted for service token-cache IPC.
    ok_resp = handle_service_request(
        store,
        {"action": "token-cache", "op": "get", "provider": "custom", "resource": "res-tcp"},
        transport="unix",
    )
    assert ok_resp["ok"] is True and ok_resp["access_token"] == "secret-tok"

    # token_cache_cli falls back cleanly to protected disk cache on owner-IPC refusal.
    monkeypatch.setattr(token_cache_cli, "_service_ipc_supported", lambda: True)
    monkeypatch.setattr(
        cli,
        "send_command",
        lambda *_a, **_k: {
            "ok": False, "error": "token_cache_requires_owner_ipc", "retryable": True,
        },
    )
    cli_res = token_cache_cli.acquire_token("custom", "res-tcp")
    assert cli_res["ok"] is True
    assert cli_res["transport"] == "disk"
    assert cli_res["access_token"] == "secret-tok"


def test_disk_entry_ahead_of_committed_rev_is_rejected_and_not_cached_in_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "ahead-rev"
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    now = 1_800_000_000.0

    writer = TokenCacheStore(cache_dir=cache_dir)
    assert writer.put("custom", "res-eq", "tok-rev1", now + 600.0, profile_fp="", now=now)
    key = token_cache._cache_key("custom", "res-eq", "")
    assert writer._read_disk_rev(key) == 1

    # Simulate an uncommitted disk entry with rev = committed_rev + 1 (2 > 1).
    uncommitted_payload = {
        "version": 1,
        "rev": 2,
        "provider": "custom",
        "resource": "res-eq",
        "access_token": "tok-uncommitted-rev2",
        "valid_until": now + 600.0,
    }
    blob = token_cache._encode_payload(uncommitted_payload)
    assert token_cache._atomic_write_private(writer._entry_path(key), blob) is True
    assert writer._read_disk_rev(key) == 1

    reader = TokenCacheStore(cache_dir=cache_dir)
    assert reader.get("custom", "res-eq", profile_fp="", now=now + 1.0) is None
    assert key not in reader._mem


@pytest.mark.skipif(sys.platform != "win32", reason="Windows named-pipe I/O deadline test")
def test_nonresponding_named_pipe_peer_times_out_and_falls_back_to_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import contextlib
    import uuid

    from agent_vault import winpipe

    home = tmp_path / "vault-home-pipe-hang"
    disk_dir = home / "token-cache"
    monkeypatch.delenv(TOKEN_CACHE_DIR_ENV, raising=False)
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(config, "home_dir", lambda: home)

    seeded = TokenCacheStore(cache_dir=disk_dir)
    assert seeded.put("custom", "res-hang", "seeded-hang-tok", time.time() + 600.0, profile_fp="")

    pipe_path = rf"\\.\pipe\agent-vault-hang-{uuid.uuid4().hex}"
    ready = threading.Event()
    done_handler = threading.Event()
    loop_holder: list[asyncio.AbstractEventLoop] = []
    release_evt_holder: list[asyncio.Event] = []
    servers_holder: list[Any] = []

    def run_hanging_pipe() -> None:
        if sys.platform != "win32":
            return
        loop = asyncio.ProactorEventLoop()
        loop_holder.append(loop)
        asyncio.set_event_loop(loop)
        release_evt = asyncio.Event()
        release_evt_holder.append(release_evt)

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                await reader.readline()
                # Connected peer intentionally stalls without sending a response.
                await release_evt.wait()
            finally:
                with contextlib.suppress(Exception):
                    writer.close()
                done_handler.set()

        async def start() -> None:
            servers_holder.extend(await winpipe.start_pipe_server(pipe_path, handle))
            ready.set()

        loop.run_until_complete(start())
        loop.run_forever()

    srv_thread = threading.Thread(target=run_hanging_pipe, daemon=True)
    srv_thread.start()
    assert ready.wait(timeout=5.0)
    try:
        # Exercise IPC-timeout fallback end-to-end against a real stalled named pipe.
        monkeypatch.setattr(token_cache_cli, "_service_ipc_supported", lambda: True)
        monkeypatch.setattr(
            cli,
            "send_command",
            lambda req, timeout=5.0, **_kw: winpipe.pipe_send(pipe_path, req, timeout=timeout),
        )
        t0 = time.monotonic()
        res = token_cache_cli.acquire_token("custom", "res-hang", ipc_timeout=0.3)
        elapsed = time.monotonic() - t0
        assert res["ok"] is True
        assert res["transport"] == "disk"
        assert res["access_token"] == "seeded-hang-tok"
        assert winpipe.last_pipe_error() == "timeout"
        assert elapsed < 2.5
    finally:
        if loop_holder and release_evt_holder:
            loop_holder[0].call_soon_threadsafe(release_evt_holder[0].set)
            done_handler.wait(timeout=2.0)

            def _stop() -> None:
                for srv in servers_holder:
                    with contextlib.suppress(Exception):
                        srv.close()
                loop_holder[0].stop()

            loop_holder[0].call_soon_threadsafe(_stop)
        srv_thread.join(timeout=3.0)
        if loop_holder:
            with contextlib.suppress(Exception):
                loop_holder[0].close()

