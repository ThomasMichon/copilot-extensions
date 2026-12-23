"""Tests for author-side CLI and local watch daemon direct fallback when federated master is unavailable."""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

from agent_pull_requests import __main__ as cli
from agent_pull_requests import master_cli, protocol_drivers
from agent_pull_requests.dynamic_subscriptions import DynamicSubscriptionStore
from agent_pull_requests.master_federation import SCHEMA as MASTER_SCHEMA
from agent_pull_requests.master_federation import MasterClient, MasterConfig, MasterUnavailableError, _TargetBinding
from agent_pull_requests.repository_contract import PROTOCOL as REPOSITORY_PROTOCOL
from agent_pull_requests.watch_contract import PRSnapshot
from agent_pull_requests.watch_daemon import WatchDaemon
from test_standalone_cli import HEAD_SHA, _FakeDriver, _isolate_env


class _FlakyMasterServer:
    """Loopback HTTP server that can return 503 outages or healthy repository-cache responses."""

    def __init__(self, *, status_code: int = 503) -> None:
        self.status_code = status_code
        self.requests: list[tuple[str, str]] = []
        self.head_sha = "f" * 40
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def _send(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                owner.requests.append(("GET", self.path))
                if owner.status_code != 200:
                    self._send(owner.status_code, {"error": "repository_service_unavailable"})
                    return
                now = int(time.time())
                if self.path == "/v1/repositories":
                    self._send(200, {
                        "protocol": REPOSITORY_PROTOCOL,
                        "namespace": "ns-test",
                        "repositories": [{
                            "target": "org-app",
                            "identity": {
                                "namespace": "ns-test",
                                "provider": "github",
                                "endpoint": "https://api.github.com",
                                "account": "acct",
                                "repo": "org/app",
                            },
                            "inventory": {"outcome": "complete", "observed_at": now},
                            "known_members": 1,
                        }],
                    })
                    return
                if self.path == "/v1/repositories/org-app/capabilities":
                    self._send(200, {
                        "protocol": REPOSITORY_PROTOCOL,
                        "namespace": "ns-test",
                        "repository_key": "1" * 64,
                        "target": "org-app",
                        "identity": {
                            "namespace": "ns-test",
                            "provider": "github",
                            "endpoint": "https://api.github.com",
                            "account": "acct",
                            "repo": "org/app",
                        },
                        "operations": ["query"],
                        "max_age_seconds": 1800,
                    })
                    return
                self._send(404, {"error": "not_found"})

            def do_POST(self) -> None:
                owner.requests.append(("POST", self.path))
                length = int(self.headers.get("Content-Length", "0"))
                if length > 0:
                    self.rfile.read(length)
                if owner.status_code != 200:
                    self._send(owner.status_code, {"error": "repository_service_unavailable"})
                    return
                now = int(time.time())
                if self.path == "/v1/repositories/org-app/query":
                    self._send(200, {
                        "protocol": REPOSITORY_PROTOCOL,
                        "namespace": "ns-test",
                        "repository_key": "1" * 64,
                        "target": "org-app",
                        "result": {
                            "identity": {
                                "namespace": "ns-test",
                                "provider": "github",
                                "endpoint": "https://api.github.com",
                                "account": "acct",
                                "repo": "org/app",
                            },
                            "inventory": {
                                "outcome": "complete",
                                "observed_at": now,
                                "pages": 1,
                                "error": "",
                                "last_complete_at": now,
                            },
                            "pulls": [{
                                "number": 42,
                                "member": True,
                                "observed_at": now,
                                "error": "",
                                "facts": {
                                    "provider": "github",
                                    "pr_state": "open",
                                    "merged": False,
                                    "head_sha": owner.head_sha,
                                    "base_ref": "main",
                                    "base_sha": "0" * 40,
                                    "mergeable": True,
                                    "checks_state": "success",
                                    "title": "Master PR",
                                    "draft": False,
                                    "reviews": [],
                                    "reviews_complete": True,
                                    "updated_at": "2026-12-23T12:00:00Z",
                                },
                            }],
                            "more": False,
                            "cursor": 1,
                            "now": now,
                        },
                    })
                    return
                self._send(404, {"error": "not_found"})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> _FlakyMasterServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def _write_master_json(state_root: Path, url: str) -> Path:
    state_root.mkdir(parents=True, exist_ok=True)
    path = state_root / "master.json"
    path.write_text(
        json.dumps({"schema": MASTER_SCHEMA, "version": 1, "url": url, "timeout_seconds": 2.0}),
        encoding="utf-8",
    )
    if os.name == "posix":
        os.chmod(path, 0o600)
    return path


def _bind_local_repo(home: Path, repo: str = "org/app") -> None:
    wt_home = home / ".agent-worktrees"
    wt_home.mkdir(parents=True, exist_ok=True)
    (wt_home / "repos.yaml").write_text(
        yaml.safe_dump({"repos": {"demo": {"remote": f"https://github.com/{repo}.git"}}}),
        encoding="utf-8",
    )
    (wt_home / "config.yaml").write_text(
        yaml.safe_dump({
            "default_branch": "main",
            "pr": {
                "enabled": True,
                "provider": "github",
                "self_approve": True,
                "merge_actor": "submitter-direct",
                "source_attribution": False,
            },
        }),
        encoding="utf-8",
    )


def test_author_lifecycle_succeeds_directly_with_bounded_probes_when_master_returns_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Every author-side CLI verb completes directly against the forge when federated master returns 503."""
    driver = _FakeDriver("github")
    state_root = _isolate_env(tmp_path, monkeypatch, {"github": driver})
    _bind_local_repo(tmp_path / "home", "org/app")

    with _FlakyMasterServer(status_code=503) as master:
        _write_master_json(state_root, master.url)

        # 1. create: succeeds directly, enrolls local author lifetime subscription, hits 503 master <= 1 time.
        master.requests.clear()
        assert cli.main([
            "create", "--repo", "org/app", "--head", "feat/resilient", "--title", "Resilient PR", "--json",
        ]) == 0
        created = json.loads(capsys.readouterr().out)
        assert created["number"] == 42
        assert created["subscription_scope"] == "pr"
        assert created["subscription_perspective"] == "author"
        assert len(master.requests) <= 1

        # 2. status: falls back directly and reports master_fallback_reason.
        master.requests.clear()
        assert cli.main(["status", "--repo", "org/app", "--number", "42", "--json"]) == 0
        st = json.loads(capsys.readouterr().out)
        assert st["number"] == 42
        assert st["master_fallback_reason"] == "master_http_error"
        assert st["transport"] == "direct-github"
        assert len(master.requests) <= 1

        # 3. wait --direct: bypasses master query cleanly and exits on terminal snapshot.
        driver.snapshot = PRSnapshot(
            pr_state="closed", merged=True, head_sha=HEAD_SHA,
            mergeable="MERGEABLE", review_decision="APPROVED", checks_state="success", provider="github",
        )
        master.requests.clear()
        assert cli.main([
            "wait", "--repo", "org/app", "--number", "42", "--direct",
            "--interval", "0", "--timeout", "5", "--json",
        ]) == 0
        wait_direct = json.loads(capsys.readouterr().out)
        assert wait_direct["merged"] is True
        assert "master_fallback_reason" not in wait_direct
        assert len(master.requests) <= 1

        # Reset snapshot to open for remaining author lifecycle commands.
        driver.snapshot = PRSnapshot(
            pr_state="open", merged=False, head_sha=HEAD_SHA,
            mergeable="MERGEABLE", review_decision="APPROVED", checks_state="success", provider="github",
        )

        # 4. update, ready, nudge, comment, threads, resolve-thread, merge --now: each hits 503 master <= 1 time.
        for argv in (
            ["update", "--repo", "org/app", "--number", "42", "--title", "Updated title", "--json"],
            ["ready", "--repo", "org/app", "--number", "42", "--json"],
            ["nudge", "--repo", "org/app", "--number", "42", "--json"],
            ["comment", "--repo", "org/app", "--number", "42", "--body", "Addressed review", "--json"],
            ["threads", "--repo", "org/app", "--number", "42", "--json"],
            ["resolve-thread", "--repo", "org/app", "--number", "42", "--thread", "PRRT_1", "--json"],
            ["merge", "--repo", "org/app", "--number", "42", "--now", "--json"],
        ):
            master.requests.clear()
            assert cli.main(argv) == 0, f"failed argv={argv!r}"
            capsys.readouterr()
            assert len(master.requests) <= 1, f"repeated dead-master probes for {argv!r}: {master.requests}"

        # Subscription was retired locally on merge even while federated master was 503.
        assert DynamicSubscriptionStore(state_root=state_root, persist=True).list_subscriptions(repo="org/app") == []


def test_unbound_target_still_fails_closed_on_master_503_for_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """An unbound repository with no local config or --protocol/--api-base fails closed on 503."""
    driver = _FakeDriver("github")
    state_root = _isolate_env(tmp_path, monkeypatch, {"github": driver})
    # Deliberately do NOT register org/unbound or pass --protocol/--api-base.
    empty_cwd = tmp_path / "no-git"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)

    with _FlakyMasterServer(status_code=503) as master:
        _write_master_json(state_root, master.url)
        rc = cli.main([
            "create", "--repo", "org/unbound", "--head", "feat/x", "--title", "Should fail closed", "--json",
        ])
        assert rc == 1
        err = json.loads(capsys.readouterr().out)["error"]
        assert "concrete local binding" in err
        assert driver.calls == []


def test_local_on_demand_watch_daemon_falls_back_on_master_503_and_recovers_after_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """wrap_daemon_bound_fetch + WatchDaemon poll single-PR subscriptions directly during 503 outages and resume master after backoff."""
    fake_mono = [1000.0]
    direct_calls: list[tuple[str, int, str, str]] = []

    def _direct_fetch(repo: str, number: int, protocol: str, api_base: str = "") -> PRSnapshot:
        direct_calls.append((repo, number, protocol, api_base))
        return PRSnapshot(
            pr_state="open", merged=False, head_sha=HEAD_SHA,
            mergeable="MERGEABLE", review_decision="APPROVED", checks_state="success", provider=protocol,
        )

    monkeypatch.setattr(protocol_drivers, "standalone_bound_fetch", _direct_fetch)

    with _FlakyMasterServer(status_code=503) as master:
        client = MasterClient(
            MasterConfig(url=master.url, timeout_seconds=2.0),
            monotonic_clock=lambda: fake_mono[0],
        )
        monkeypatch.setattr(master_cli, "resolve_client", lambda **_kw: client)
        bound = master_cli.wrap_daemon_bound_fetch(state_root=tmp_path)

        # Poll 1 during 503 outage: probes master once, records backoff, falls back to direct forge.
        snap1 = bound("org/app", 42, "github", "")
        assert snap1.head_sha == HEAD_SHA
        assert len(direct_calls) == 1
        reqs_after_first = len(master.requests)
        assert reqs_after_first == 1

        # Poll 2 inside 30s backoff window: skips dead master completely (0 new master requests).
        fake_mono[0] += 5.0
        snap2 = bound("org/app", 42, "github", "")
        assert snap2.head_sha == HEAD_SHA
        assert len(direct_calls) == 2
        assert len(master.requests) == reqs_after_first

        # Lightweight local WatchDaemon tracks only the explicitly requested single PR without repo filters.
        daemon = WatchDaemon(
            fetch=lambda repo, num: _direct_fetch(repo, num, "github", ""),
            bound_fetch=bound,
            poll_interval=60.0,
            idle_exit=60.0,
            persist=True,
            state_root=tmp_path,
        )
        try:
            ensured = daemon.compute("ensure_subscription", {
                "scope": "pr", "repo": "org/app", "number": 42,
                "protocol": "github", "api_base": "", "perspective": "author",
            })
            assert ensured["ok"] is True
            cached = daemon.compute("cached_snapshot", {
                "repo": "org/app", "number": 42, "protocol": "github",
                "api_base": "", "fetch_on_miss": True,
            })
            assert cached["ok"] is True
            assert cached["snapshot"]["head_sha"] == HEAD_SHA
        finally:
            daemon.close()

        # Master recovers and backoff expires -> bound fetch automatically resumes federated master!
        master.status_code = 200
        fake_mono[0] += 60.0
        snap3 = bound("org/app", 42, "github", "")
        assert snap3.head_sha == master.head_sha


def test_bound_fetch_stays_fail_closed_on_master_security_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Security and integrity errors from the master must never silently fall back to direct forge polling."""
    class _SpoofedMaster:
        def resolve_target(self, repo: str, **_kw: Any) -> str:
            return "org-app"

        def _binding(self, target: str, **_kw: Any) -> _TargetBinding:
            return _TargetBinding(
                protocol=REPOSITORY_PROTOCOL,
                namespace="ns",
                repository_key="k",
                target=target,
                repo="org/app",
                provider="github",
                endpoint="https://api.github.com",
            )

        def fetch_pr(
            self, repo: str, number: int, *, expected_provider: str | None = None,
        ) -> tuple[PRSnapshot, dict[str, Any]]:
            raise MasterUnavailableError("master_identity_mismatch", "spoofed target identity")

    direct_calls: list[str] = []

    def _unexpected_direct(*_a: Any, **_k: Any) -> PRSnapshot:
        direct_calls.append("called")
        return PRSnapshot(pr_state="open", provider="github")

    monkeypatch.setattr(master_cli, "resolve_client", lambda **_kw: _SpoofedMaster())
    monkeypatch.setattr(protocol_drivers, "standalone_bound_fetch", _unexpected_direct)
    bound = master_cli.wrap_daemon_bound_fetch(state_root=tmp_path)
    with pytest.raises(MasterUnavailableError) as exc_info:
        bound("org/app", 42, "github", "")
    assert exc_info.value.code == "master_identity_mismatch"
    assert direct_calls == []


def test_wait_direct_bypasses_stale_watch_daemon_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """wait --direct must bypass a stale OPEN snapshot from a running WatchDaemon and query the forge."""
    driver = _FakeDriver("github")
    driver.snapshot = PRSnapshot(
        pr_state="closed", merged=True, head_sha=HEAD_SHA,
        mergeable="MERGEABLE", review_decision="APPROVED", checks_state="success", provider="github",
    )
    _isolate_env(tmp_path, monkeypatch, {"github": driver})
    _bind_local_repo(tmp_path / "home", "org/app")

    daemon_cached_calls = 0

    def _stale_daemon(kind: str, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        nonlocal daemon_cached_calls
        if kind == "cached_snapshot":
            daemon_cached_calls += 1
            return {
                "ok": True,
                "hit": True,
                "snapshot": {
                    "pr_state": "open",
                    "merged": False,
                    "head_sha": HEAD_SHA,
                    "mergeable": "MERGEABLE",
                    "review_decision": "",
                    "checks_state": "pending",
                    "provider": "github",
                },
            }
        return {"ok": True}

    monkeypatch.setattr(cli, "_watch_request", _stale_daemon)
    assert cli.main([
        "wait", "--repo", "org/app", "--number", "42", "--direct",
        "--interval", "0", "--timeout", "1", "--json",
    ]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["merged"] is True
    assert out["transport"] == "direct-github"
    assert daemon_cached_calls == 0


def test_supports_binding_records_backoff_and_isolates_two_harness_masters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Support checks share backoff with polling, and a 503 on harness A never suppresses healthy harness B."""
    from agent_pull_requests.master_harness import HarnessDeclaration

    fake_mono = [2000.0]
    direct_calls: list[tuple[str, int]] = []

    def _direct_fetch(repo: str, number: int, protocol: str, api_base: str = "") -> PRSnapshot:
        direct_calls.append((repo, number))
        return PRSnapshot(pr_state="open", merged=False, head_sha=HEAD_SHA, provider=protocol)

    monkeypatch.setattr(protocol_drivers, "standalone_bound_fetch", _direct_fetch)

    with (
        _FlakyMasterServer(status_code=503) as master_a,
        _FlakyMasterServer(status_code=200) as master_b,
    ):
        master_b.head_sha = "e" * 40
        cfg = MasterConfig(
            url=master_a.url,
            timeout_seconds=2.0,
            harnesses={
                "harness-a": HarnessDeclaration(
                    harness_id="harness-a",
                    url=master_a.url,
                    repos=("org/down",),
                ),
                "harness-b": HarnessDeclaration(
                    harness_id="harness-b",
                    url=master_b.url,
                    repos=("org/app",),
                ),
            },
        )
        router = MasterClient(cfg, monotonic_clock=lambda: fake_mono[0])
        monkeypatch.setattr(master_cli, "resolve_client", lambda **_kw: router)
        bound = master_cli.wrap_daemon_bound_fetch(state_root=tmp_path)
        supports = getattr(bound, "supports_binding")

        # 1. supports_binding on down harness A probes master A once and records backoff on harness A's client.
        assert supports("org/down", "github", "") is True
        assert len(master_a.requests) == 1

        # 2. Immediate _bound_fetch for org/down reuses backoff (0 extra probes to master A) and polls direct forge.
        snap_a = bound("org/down", 7, "github", "")
        assert snap_a.head_sha == HEAD_SHA
        assert len(master_a.requests) == 1
        assert direct_calls == [("org/down", 7)]

        # 3. Healthy harness B is completely unaffected by harness A's outage and serves directly from master B!
        snap_b = bound("org/app", 42, "github", "")
        assert snap_b.head_sha == master_b.head_sha
        assert direct_calls == [("org/down", 7)]
        assert len(master_b.requests) >= 1
