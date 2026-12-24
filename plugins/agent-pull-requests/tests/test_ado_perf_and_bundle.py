"""Tests for ADO AAD token cache, bounded parallel ADO diff synthesis, and ``bundle``."""

from __future__ import annotations

import base64
import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests import protocol_ado_auth_cache, protocol_azure_devops
from agent_pull_requests.protocol_ado_auth_cache import (
    AAD_CACHE_DIR_ENV,
    AAD_CACHE_DISABLE_ENV,
    AAD_VAULT_CACHE_DISABLE_ENV,
    DEFAULT_AAD_CACHE_MAX_TTL_S,
    get_or_mint_ado_aad_token,
    invalidate_cached_ado_aad_token,
    read_cached_ado_aad_token,
)
from agent_pull_requests.protocol_azure_devops import AzureDevOpsProtocolDriver
from agent_pull_requests.protocol_azure_devops_diff import fetch_ado_diff
from agent_pull_requests.protocol_base import ADO_AAD_RESOURCE, ProtocolError, ResolvedToken
from agent_pull_requests.repo_config import ResolvedRepoConfig


class _LoopbackServer:
    def __init__(self, handler_fn: Any) -> None:
        class _H(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                status, body, content_type = handler_fn(self.path, dict(self.headers))
                raw = json.dumps(body).encode("utf-8") if isinstance(body, (dict, list)) else body
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._srv = HTTPServer(("127.0.0.1", 0), _H)
        self.base_url = f"http://127.0.0.1:{self._srv.server_port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


def _fake_jwt(exp: int) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"RS256"}').decode("ascii").rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode("utf-8")).decode("ascii").rstrip("=")
    return f"{hdr}.{body}.sig"


def test_aad_token_cache_hit_invalidation_profile_change_and_disable_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "cache"
    az_dir = tmp_path / "azure"
    az_dir.mkdir()
    profile = az_dir / "azureProfile.json"
    profile.write_text('{"subscriptions":[]}', encoding="utf-8")

    monkeypatch.setenv("AZURE_CONFIG_DIR", str(az_dir))
    monkeypatch.setenv(AAD_CACHE_DIR_ENV, str(cache_dir))
    monkeypatch.delenv(AAD_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.setenv(AAD_VAULT_CACHE_DISABLE_ENV, "1")
    monkeypatch.setattr(
        "agent_pull_requests.protocol_ado_auth_cache.shutil.which",
        lambda name: "az" if name == "az" else None,
    )

    mint_count = 0
    future_exp = int(time.time()) + 3600

    def fake_run(_argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal mint_count
        mint_count += 1
        tok = _fake_jwt(future_exp) + f"-{mint_count}"
        return subprocess.CompletedProcess(
            ["az"], 0, stdout=json.dumps({"accessToken": tok, "expires_on": future_exp}), stderr="",
        )

    monkeypatch.setattr("agent_pull_requests.protocol_ado_auth_cache.subprocess.run", fake_run)

    # First call mints; second call hits disk cache (mint_count stays 1).
    t1 = get_or_mint_ado_aad_token(ADO_AAD_RESOURCE)
    t2 = get_or_mint_ado_aad_token(ADO_AAD_RESOURCE)
    assert t1 is not None and t1 == t2 and mint_count == 1

    # Cache TTL is capped at DEFAULT_AAD_CACHE_MAX_TTL_S even when JWT exp is 1h away.
    cached_files = list(cache_dir.glob("ado-aad-*.json"))
    assert len(cached_files) == 1
    stored = json.loads(cached_files[0].read_text(encoding="utf-8"))
    assert stored["valid_until"] <= time.time() + DEFAULT_AAD_CACHE_MAX_TTL_S + 2

    # Invalidation forces re-mint.
    invalidate_cached_ado_aad_token(ADO_AAD_RESOURCE)
    assert read_cached_ado_aad_token(ADO_AAD_RESOURCE) is None
    t3 = get_or_mint_ado_aad_token(ADO_AAD_RESOURCE)
    assert t3 is not None and t3 != t1 and mint_count == 2

    # Profile change (e.g. az login / account switch) changes cache key immediately.
    profile.write_text('{"subscriptions":[{"id":"sub-2"}]}', encoding="utf-8")
    t4 = get_or_mint_ado_aad_token(ADO_AAD_RESOURCE)
    assert t4 is not None and t4 != t3 and mint_count == 3

    # Opt-out env var bypasses cache completely.
    monkeypatch.setenv(AAD_CACHE_DISABLE_ENV, "1")
    t5 = get_or_mint_ado_aad_token(ADO_AAD_RESOURCE)
    assert t5 is not None and t5 != t4 and mint_count == 4


def test_aad_cache_skips_publication_when_profile_changes_during_mint_and_rejects_unprivate_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "cache"
    az_dir = tmp_path / "azure"
    az_dir.mkdir()
    profile = az_dir / "azureProfile.json"
    profile.write_text('{"subscriptions":[{"id":"acct-1"}]}', encoding="utf-8")

    monkeypatch.setenv("AZURE_CONFIG_DIR", str(az_dir))
    monkeypatch.setenv(AAD_CACHE_DIR_ENV, str(cache_dir))
    monkeypatch.delenv(AAD_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.setenv(AAD_VAULT_CACHE_DISABLE_ENV, "1")
    monkeypatch.setattr(
        "agent_pull_requests.protocol_ado_auth_cache.shutil.which",
        lambda name: "az" if name == "az" else None,
    )

    calls = 0
    future_exp = int(time.time()) + 3600

    def switching_run(_argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            # Simulate `az account set` mutating the profile while minting acct-1's token.
            profile.write_text('{"subscriptions":[{"id":"acct-2-longer"}]}', encoding="utf-8")
            tok = _fake_jwt(future_exp) + "-acct1"
        else:
            tok = _fake_jwt(future_exp) + "-acct2"
        return subprocess.CompletedProcess(
            ["az"], 0, stdout=json.dumps({"accessToken": tok, "expires_on": future_exp}), stderr="",
        )

    monkeypatch.setattr("agent_pull_requests.protocol_ado_auth_cache.subprocess.run", switching_run)

    first = get_or_mint_ado_aad_token(ADO_AAD_RESOURCE)
    assert first is not None and first.endswith("-acct1")
    # Must NOT have cached acct-1's token under acct-2's profile key!
    assert read_cached_ado_aad_token(ADO_AAD_RESOURCE) is None
    second = get_or_mint_ado_aad_token(ADO_AAD_RESOURCE)
    assert second is not None and second.endswith("-acct2") and calls == 2
    assert read_cached_ado_aad_token(ADO_AAD_RESOURCE) == second

    # If require_private rejects the cache file (e.g. shared/world-readable storage), read bypasses it.
    monkeypatch.setattr(
        protocol_ado_auth_cache,
        "require_private",
        lambda _p: (_ for _ in ()).throw(PermissionError("not owner-private")),
    )
    assert read_cached_ado_aad_token(ADO_AAD_RESOURCE) is None


def test_ado_explicit_sha_file_read_invalidates_cached_bearer_on_401_and_203(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests.protocol_azure_devops_diff import fetch_ado_file

    cache_dir = tmp_path / "cache"
    monkeypatch.setenv(AAD_CACHE_DIR_ENV, str(cache_dir))
    monkeypatch.delenv(AAD_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.setenv(AAD_VAULT_CACHE_DISABLE_ENV, "1")

    responses: list[tuple[int, Any, str]] = [
        (401, b"Unauthorized", "text/plain"),
        (203, b"<html>Sign in</html>", "text/html"),
        (203, b"<html>" + (b"x" * 256) + b"</html>", "text/html"),
    ]

    def handler(_path: str, _headers: dict[str, str]) -> tuple[int, Any, str]:
        return responses.pop(0)

    srv = _LoopbackServer(handler)
    try:
        cfg = ResolvedRepoConfig(
            repo="Proj/Repo", protocol="azure-devops", perspective="reviewer", api_base=srv.base_url,
        )
        tok = ResolvedToken(value="stale-bearer", auth_kind="bearer")
        drv = AzureDevOpsProtocolDriver()
        sha = "a" * 40

        protocol_ado_auth_cache.write_cached_ado_aad_token(
            ADO_AAD_RESOURCE, "stale-bearer", time.time() + 600, cache_dir=cache_dir,
        )
        with pytest.raises(ProtocolError, match="HTTP 401"):
            fetch_ado_file(drv, "Proj/Repo", None, "src/a.py", ref=sha, config=cfg, token=tok)
        assert read_cached_ado_aad_token(ADO_AAD_RESOURCE, cache_dir=cache_dir) is None

        protocol_ado_auth_cache.write_cached_ado_aad_token(
            ADO_AAD_RESOURCE, "stale-bearer-2", time.time() + 600, cache_dir=cache_dir,
        )
        with pytest.raises(ProtocolError, match="sign-in page"):
            fetch_ado_file(drv, "Proj/Repo", None, "src/a.py", ref=sha, config=cfg, token=tok)
        assert read_cached_ado_aad_token(ADO_AAD_RESOURCE, cache_dir=cache_dir) is None

        # Oversized HTTP 203 sign-in page exceeding max_bytes must still invalidate cached bearer.
        protocol_ado_auth_cache.write_cached_ado_aad_token(
            ADO_AAD_RESOURCE, "stale-bearer-3", time.time() + 600, cache_dir=cache_dir,
        )
        with pytest.raises(ProtocolError):
            fetch_ado_file(
                drv, "Proj/Repo", None, "src/a.py", ref=sha, max_bytes=16, config=cfg, token=tok,
            )
        assert read_cached_ado_aad_token(ADO_AAD_RESOURCE, cache_dir=cache_dir) is None
    finally:
        srv.close()


def test_parallel_ado_diff_stops_scheduling_and_ignores_post_budget_errors() -> None:
    entries = [{"item": {"path": f"/src/f{i}.py"}, "changeType": "add"} for i in range(6)]
    requested: list[str] = []

    def handler(path: str, _headers: dict[str, str]) -> tuple[int, Any, str]:
        if "/pullRequests/15?" in path:
            return 200, {
                "pullRequestId": 15, "status": "active",
                "lastMergeSourceCommit": {"commitId": "b" * 40},
                "lastMergeTargetCommit": {"commitId": "a" * 40},
                "repository": {"name": "Repo", "project": {"name": "Proj"}},
            }, "application/json"
        if "/iterations?" in path:
            return 200, {
                "value": [{
                    "id": 1,
                    "sourceRefCommit": {"commitId": "b" * 40},
                    "targetRefCommit": {"commitId": "a" * 40},
                    "commonRefCommit": {"commitId": "c" * 40},
                }],
            }, "application/json"
        if "/iterations/1/changes?" in path:
            return 200, {"changeEntries": entries}, "application/json"
        if "/items?" in path:
            requested.append(path)
            if "f0.py" in path or "f1.py" in path:
                return 200, ("x" * 180 + "\n").encode("utf-8"), "application/octet-stream"
            # Later files return HTTP 500 — must NOT abort once f1 exhausts max_total_bytes!
            return 500, b"boom", "text/plain"
        return 404, {}, "application/json"

    srv = _LoopbackServer(handler)
    try:
        cfg = ResolvedRepoConfig(
            repo="Proj/Repo", protocol="azure-devops", perspective="reviewer", api_base=srv.base_url,
        )
        tok = ResolvedToken(value="pat", auth_kind="basic-pat")
        drv = AzureDevOpsProtocolDriver()
        out = fetch_ado_diff(
            drv, "Proj/Repo", 15, max_total_bytes=350, max_workers=2, config=cfg, token=tok,
        )
        assert out["truncated"] is True
        assert "diff --git a/src/f0.py b/src/f0.py" in out["diff"]
        assert "diff --git a/src/f1.py b/src/f1.py" not in out["diff"]
        assert len(out["omitted_files"]) == 5
        assert all(item["reason"] == "diff_budget_exceeded" for item in out["omitted_files"])
        # Bounded window (2) must not schedule f3/f4/f5 after f1 exhausts budget.
        assert not any("f4.py" in p or "f5.py" in p for p in requested)
    finally:
        srv.close()


def test_ado_driver_invalidates_cached_bearer_token_on_401_and_203(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "cache"
    monkeypatch.setenv(AAD_CACHE_DIR_ENV, str(cache_dir))
    monkeypatch.delenv(AAD_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.setenv(AAD_VAULT_CACHE_DISABLE_ENV, "1")

    responses: list[tuple[int, Any, str]] = [
        (401, {"message": "Unauthorized"}, "application/json"),
        (203, b"<html>Sign in</html>", "text/html"),
    ]

    def handler(_path: str, _headers: dict[str, str]) -> tuple[int, Any, str]:
        return responses.pop(0)

    srv = _LoopbackServer(handler)
    try:
        tok = ResolvedToken(value="stale-bearer", auth_kind="bearer")
        drv = AzureDevOpsProtocolDriver()

        protocol_ado_auth_cache.write_cached_ado_aad_token(
            ADO_AAD_RESOURCE, "stale-bearer", time.time() + 600, cache_dir=cache_dir,
        )
        assert read_cached_ado_aad_token(ADO_AAD_RESOURCE, cache_dir=cache_dir) == "stale-bearer"
        status, _ = drv._request("GET", f"{srv.base_url}/test", token=tok)
        assert status == 401
        assert read_cached_ado_aad_token(ADO_AAD_RESOURCE, cache_dir=cache_dir) is None

        protocol_ado_auth_cache.write_cached_ado_aad_token(
            ADO_AAD_RESOURCE, "stale-bearer-2", time.time() + 600, cache_dir=cache_dir,
        )
        with pytest.raises(ProtocolError, match="sign-in page"):
            drv._request("GET", f"{srv.base_url}/test2", token=tok)
        assert read_cached_ado_aad_token(ADO_AAD_RESOURCE, cache_dir=cache_dir) is None
    finally:
        srv.close()


def test_parallel_ado_diff_preserves_deterministic_order_and_respects_max_files() -> None:
    entries = [
        {"item": {"path": f"/src/f{i}.py"}, "changeType": "edit"}
        for i in range(6)
    ]

    def handler(path: str, _headers: dict[str, str]) -> tuple[int, Any, str]:
        if "/pullRequests/15?" in path:
            return 200, {
                "pullRequestId": 15,
                "status": "active",
                "lastMergeSourceCommit": {"commitId": "b" * 40},
                "lastMergeTargetCommit": {"commitId": "a" * 40},
                "repository": {"name": "Repo", "project": {"name": "Proj"}},
            }, "application/json"
        if "/iterations?" in path:
            return 200, {
                "value": [{
                    "id": 1,
                    "sourceRefCommit": {"commitId": "b" * 40},
                    "targetRefCommit": {"commitId": "a" * 40},
                    "commonRefCommit": {"commitId": "c" * 40},
                }],
            }, "application/json"
        if "/iterations/1/changes?" in path:
            return 200, {"changeEntries": entries}, "application/json"
        if "/items?" in path:
            # Delay earlier files slightly longer than later files to prove output stays ordered.
            for i in range(6):
                if f"f{i}.py" in path:
                    if i == 0:
                        time.sleep(0.05)
                    ver = "new" if ("b" * 40) in path else "old"
                    return 200, f"line-{i}-{ver}\n".encode("utf-8"), "application/octet-stream"
        return 404, {"message": f"unexpected {path}"}, "application/json"

    srv = _LoopbackServer(handler)
    try:
        cfg = ResolvedRepoConfig(
            repo="Proj/Repo", protocol="azure-devops", perspective="reviewer", api_base=srv.base_url,
        )
        tok = ResolvedToken(value="pat", auth_kind="basic-pat")
        drv = AzureDevOpsProtocolDriver()
        out = fetch_ado_diff(drv, "Proj/Repo", 15, max_files=4, max_workers=4, config=cfg, token=tok)
        headers = [ln for ln in out["diff"].splitlines() if ln.startswith("diff --git ")]
        assert headers == [
            "diff --git a/src/f0.py b/src/f0.py",
            "diff --git a/src/f1.py b/src/f1.py",
            "diff --git a/src/f2.py b/src/f2.py",
            "diff --git a/src/f3.py b/src/f3.py",
        ]
        assert out["truncated"] is True
        assert out["omitted_files"] == [
            {"path": "/src/f4.py", "reason": "max_files_exceeded"},
            {"path": "/src/f5.py", "reason": "max_files_exceeded"},
        ]
    finally:
        srv.close()


def test_standalone_bundle_resolves_token_once_and_fetches_sections_concurrently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    monkeypatch.setenv("AGENT_PULL_REQUESTS_STATE_ROOT", str(state_root))
    monkeypatch.setenv("AGENT_PULL_REQUESTS_DISABLE_WATCH_AUTOSTART", "1")
    monkeypatch.setattr(cli, "_state_root", lambda: state_root)

    token_calls = 0

    def counting_token(_cfg: Any) -> ResolvedToken:
        nonlocal token_calls
        token_calls += 1
        return ResolvedToken(value="ado-pat", auth_kind="basic-pat")

    monkeypatch.setattr(protocol_azure_devops, "resolve_driver_token", counting_token)

    def handler(path: str, _headers: dict[str, str]) -> tuple[int, Any, str]:
        if "/pullRequests/15?" in path:
            return 200, {
                "pullRequestId": 15,
                "status": "active",
                "title": "Bundle PR",
                "sourceRefName": "refs/heads/feat",
                "targetRefName": "refs/heads/main",
                "lastMergeSourceCommit": {"commitId": "b" * 40},
                "lastMergeTargetCommit": {"commitId": "a" * 40},
                "repository": {"name": "Repo", "project": {"name": "Proj", "id": "proj-1"}},
            }, "application/json"
        if "/iterations?" in path:
            return 200, {
                "value": [{
                    "id": 1,
                    "sourceRefCommit": {"commitId": "b" * 40},
                    "targetRefCommit": {"commitId": "a" * 40},
                    "commonRefCommit": {"commitId": "c" * 40},
                }],
            }, "application/json"
        if "/iterations/1/changes?" in path:
            return 200, {"changeEntries": [{"item": {"path": "/src/a.py"}, "changeType": "add"}]}, "application/json"
        if "/items?" in path:
            return 200, b"print('ok')\n", "application/octet-stream"
        if "/statuses?" in path:
            return 200, {"value": []}, "application/json"
        if "/policy/evaluations?" in path:
            return 200, {"value": []}, "application/json"
        if "/threads?" in path:
            return 200, {"value": []}, "application/json"
        return 404, {"message": f"unexpected {path}"}, "application/json"

    srv = _LoopbackServer(handler)
    try:
        rc = cli.main([
            "bundle", "--repo", "Proj/Repo", "--number", "15",
            "--protocol", "azure-devops", "--api-base", srv.base_url, "--json",
        ])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert token_calls == 1
        assert payload["status"]["number"] == 15
        assert payload["checks"]["state"] in {"none", "success", "pending", ""}
        assert payload["threads"]["threads"] == []
        assert "diff --git a/src/a.py b/src/a.py" in payload["diff"]["diff"]

        # Optional skip flags omit unselected sections.
        rc2 = cli.main([
            "bundle", "--repo", "Proj/Repo", "--number", "15",
            "--protocol", "azure-devops", "--api-base", srv.base_url,
            "--no-checks", "--no-diff", "--json",
        ])
        assert rc2 == 0
        payload2 = json.loads(capsys.readouterr().out)
        assert payload2["checks"] is None and payload2["diff"] is None
        assert payload2["status"]["number"] == 15 and payload2["threads"] is not None
    finally:
        srv.close()
