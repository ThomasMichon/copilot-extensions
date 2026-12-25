"""Tests for federated vs standalone dynamic subscription parity (M5.4).

Verifies that when ``master.json`` is configured, local ``agent-pull-requests``
verbs and ``subscribe`` / ``subscriptions`` CLI commands push ``temp``, ``pr``
(Author/Reviewer lifetime), and whole-repo ``repo`` filter-intent subscriptions
upstream to the federated gateway; and when unconfigured (or ``--local-only``),
they run identically standalone with zero network traffic.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests.dynamic_subscriptions import DynamicSubscriptionStore
from agent_pull_requests.dynamic_subscriptions_federation import (
    DYNAMIC_SUBSCRIPTIONS_PROTOCOL,
    capability_advertisement,
    validate_ensure_request,
    validate_list_request,
    validate_observe_request,
    validate_retire_request,
)
from agent_pull_requests.master_federation import SCHEMA as MASTER_SCHEMA
from agent_pull_requests.repo_config import ResolvedRepoConfig
from agent_pull_requests.repository_contract import PROTOCOL as REPOSITORY_PROTOCOL
from agent_pull_requests.standalone_subscriptions import (
    enroll_for_author_lifecycle,
    enroll_for_read,
    enroll_for_review_lifecycle,
    observe_snapshot,
    retire_for_pr,
)
from agent_pull_requests.watch_contract import PRSnapshot


class _FakeFederatedMaster:
    """Minimal loopback master implementing /v1/repositories and /v1/subscriptions."""

    def __init__(self, state_root: Path, *, advertise_subscriptions: bool = True) -> None:
        self.namespace = "test-fed-ns"
        self.advertise_subscriptions = advertise_subscriptions
        self.store = DynamicSubscriptionStore(state_root=state_root, persist=True)
        self.requests: list[tuple[str, str]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def _send(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                owner.requests.append(("GET", self.path))
                if self.path == "/v1/repositories":
                    payload: dict[str, Any] = {
                        "protocol": REPOSITORY_PROTOCOL,
                        "namespace": owner.namespace,
                        "repositories": [],
                    }
                    if owner.advertise_subscriptions:
                        payload["dynamic_subscriptions"] = capability_advertisement()
                    self._send(200, payload)
                    return
                self._send(404, {"error": "not_found"})

            def do_POST(self) -> None:
                owner.requests.append(("POST", self.path))
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if not owner.advertise_subscriptions:
                    self._send(404, {"error": "dynamic_subscriptions_unsupported"})
                    return
                if body.get("protocol") != DYNAMIC_SUBSCRIPTIONS_PROTOCOL or body.get("namespace") != owner.namespace:
                    self._send(409, {"error": "subscription_binding_mismatch"})
                    return
                req = body["request"]
                if self.path == "/v1/subscriptions/ensure":
                    v = validate_ensure_request(req)
                    res = owner.store.ensure(
                        scope=v["scope"], repo=v["repo"], protocol=v["protocol"],
                        perspective=v["perspective"], number=v["number"],
                        api_base=v["api_base"], subscriber_id=v["subscriber_id"],
                        filter_intent=v.get("filter_intent"),
                        idle_ttl_seconds=v["idle_ttl_seconds"],
                        max_staleness_seconds=v["max_staleness_seconds"],
                        ttl_seconds=v["ttl_seconds"],
                    )
                    self._send(200, {"protocol": DYNAMIC_SUBSCRIPTIONS_PROTOCOL, "namespace": owner.namespace, "result": res})
                    return
                if self.path == "/v1/subscriptions/retire":
                    v = validate_retire_request(req)
                    if "subscription_id" in v:
                        cancelled = owner.store.cancel(v["subscription_id"])
                        retired = [cancelled] if cancelled is not None else []
                    else:
                        retired = owner.store.abandon_pr(
                            v["repo"], v["number"],
                            protocol=v.get("protocol"), api_base=v.get("api_base"), perspective=v.get("perspective"),
                        )
                    self._send(200, {"protocol": DYNAMIC_SUBSCRIPTIONS_PROTOCOL, "namespace": owner.namespace, "result": {"retired": retired, "retired_count": len(retired)}})
                    return
                if self.path == "/v1/subscriptions/observe":
                    v = validate_observe_request(req)
                    sd = v["snapshot"]
                    snap = PRSnapshot(
                        pr_state=sd["pr_state"], merged=sd["merged"], head_sha=sd["head_sha"],
                        mergeable=sd["mergeable"], review_decision=sd["review_decision"],
                        checks_state=sd["checks_state"], updated_at=sd["updated_at"], provider=sd["provider"],
                    )
                    retired = owner.store.observe_snapshot(
                        v["repo"], v["number"], snap, protocol=v["protocol"], api_base=v["api_base"],
                    )
                    self._send(200, {"protocol": DYNAMIC_SUBSCRIPTIONS_PROTOCOL, "namespace": owner.namespace, "result": {"observed": True, "retired": retired, "retired_count": len(retired)}})
                    return
                if self.path == "/v1/subscriptions/list":
                    v = validate_list_request(req)
                    subs = owner.store.list_subscriptions(
                        scope=v.get("scope"), perspective=v.get("perspective"),
                        repo=v.get("repo"), protocol=v.get("protocol"),
                        api_base=v.get("api_base"), include_retired=bool(v.get("include_retired", False)),
                    )
                    if v.get("subscription_id") is not None:
                        subs = [s for s in subs if s.get("subscription_id") == v["subscription_id"]]
                    self._send(200, {
                        "protocol": DYNAMIC_SUBSCRIPTIONS_PROTOCOL,
                        "namespace": owner.namespace,
                        "result": {
                            "subscriptions": subs,
                            "active_pr_targets": [
                                {"repo": r, "number": n, "protocol": p, "api_base": a}
                                for r, n, p, a in owner.store.active_pr_targets()
                            ],
                            "active_repo_targets": owner.store.active_repo_targets(),
                        },
                    })
                    return
                self._send(404, {"error": "not_found"})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_port}"

    def __enter__(self) -> _FakeFederatedMaster:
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
        json.dumps({"schema": MASTER_SCHEMA, "version": 1, "url": url}),
        encoding="utf-8",
    )
    return path


def test_federated_cli_and_standalone_verbs_push_intent_upstream_and_run_standalone_without_master(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    local_state = tmp_path / "local-state"
    master_state = tmp_path / "master-state"
    home.mkdir()
    local_state.mkdir()
    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(local_state))
    monkeypatch.delenv("AGENT_PULL_REQUESTS_MASTER_CONFIG", raising=False)
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    monkeypatch.setattr(cli, "_watch_request", lambda *_a, **_k: {"error": "daemon down"})

    cfg = ResolvedRepoConfig(repo="org/app", protocol="github", perspective="author")

    # 1. Standalone (NO master.json): verbs enroll & retire purely locally without federation fields:
    r_local = enroll_for_author_lifecycle("org/app", 10, config=cfg, state_root=local_state)
    assert r_local["ok"] is True
    assert "federated" not in r_local
    retire_for_pr("org/app", 10, config=cfg, state_root=local_state)

    # 2. Federated (master.json pointing to loopback master with dynamic_subscriptions):
    with _FakeFederatedMaster(master_state, advertise_subscriptions=True) as master:
        _write_master_json(local_state, master.url)

        # Standalone verbs automatically push temp, pr/author, pr/reviewer, and terminal retire upstream:
        r_temp = enroll_for_read("arbitrary/repo", None, config=ResolvedRepoConfig(repo="arbitrary/repo", protocol="github", perspective="author"), state_root=local_state)
        assert r_temp["federated"] is True
        r_author = enroll_for_author_lifecycle("org/app", 21, config=cfg, state_root=local_state)
        assert r_author["federated"] is True
        r_review = enroll_for_review_lifecycle("org/app", 22, config=cfg, state_root=local_state)
        assert r_review["federated"] is True
        assert len(master.store.list_subscriptions()) == 3

        # Terminal snapshot observed locally retires the PR on BOTH local and upstream master:
        observe_snapshot(
            "org/app", 21,
            PRSnapshot(pr_state="closed", merged=True, head_sha="a" * 40, provider="github"),
            config=cfg, state_root=local_state,
        )
        assert len(master.store.list_subscriptions(scope="pr", repo="org/app")) == 1
        retire_for_pr("org/app", 22, config=cfg, state_root=local_state)
        assert len(master.store.list_subscriptions(scope="pr", repo="org/app")) == 0

        # CLI `subscribe` with whole-repo filter intent routes to upstream master:
        assert cli.main([
            "subscribe",
            "--repo", "org/app",
            "--scope", "repo",
            "--perspective", "reviewer",
            "--subscriber-id", "subproc-emitter",
            "--filter", '{"protocol":"agent-pull-requests.filters/v1","where":{"from":{"users":["alice"]}}}',
            "--json",
        ]) == 0
        sub_out = json.loads(capsys.readouterr().out)
        assert sub_out["source"] == "master" and sub_out["federated"] is True
        master_sub_id = sub_out["subscription"]["subscription_id"]

        # CLI `subscriptions list` reads authoritative subscriptions from upstream master:
        assert cli.main(["subscriptions", "list", "--scope", "repo", "--json"]) == 0
        list_out = json.loads(capsys.readouterr().out)
        assert list_out["source"] == "master"
        assert len(list_out["subscriptions"]) == 1
        assert list_out["subscriptions"][0]["subscriber_id"] == "subproc-emitter"

        # CLI `subscriptions cancel` cancels upstream subscription:
        assert cli.main(["subscriptions", "cancel", master_sub_id, "--json"]) == 0
        cancel_out = json.loads(capsys.readouterr().out)
        assert cancel_out["ok"] is True and cancel_out["source"] == "master"
        assert len(master.store.list_subscriptions(scope="repo")) == 0

        # `--local-only` bypasses master completely:
        before_reqs = len(master.requests)
        assert cli.main(["subscribe", "--repo", "org/local-only", "--number", "3", "--local-only", "--json"]) == 0
        capsys.readouterr()
        assert len(master.requests) == before_reqs

    # 3. Older read-only master (does NOT advertise dynamic_subscriptions) falls back cleanly to local:
    with _FakeFederatedMaster(tmp_path / "legacy-master", advertise_subscriptions=False) as legacy:
        _write_master_json(local_state, legacy.url)
        assert cli.main(["subscriptions", "list", "--json"]) == 0
        legacy_out = json.loads(capsys.readouterr().out)
        assert legacy_out["ok"] is True
        assert legacy_out["federated"] is False
        assert "does not advertise" in legacy_out["federation_note"]


def test_federated_round1_fixes_daemon_mirror_identity_cancel_explicit_master_and_concrete_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify daemon mirroring, full-identity local cancel, explicit --master-config propagation, offline lifetime sync, and concrete inferred binding."""
    import shutil
    import subprocess

    home = tmp_path / "home"
    local_state = tmp_path / "local-state"
    default_master_state = tmp_path / "default-master"
    explicit_master_state = tmp_path / "explicit-master"
    home.mkdir()
    local_state.mkdir()
    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(local_state))
    monkeypatch.delenv("AGENT_PULL_REQUESTS_MASTER_CONFIG", raising=False)
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)

    daemon_calls: list[tuple[str, dict[str, Any]]] = []
    local_store = DynamicSubscriptionStore(state_root=local_state, persist=True)

    def _fake_daemon(kind: str, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        daemon_calls.append((kind, dict(payload)))
        if kind == "ensure_subscription":
            return {"ok": True, **local_store.ensure(
                scope=payload["scope"], repo=payload["repo"], protocol=payload["protocol"],
                perspective=payload["perspective"], number=payload.get("number"),
                api_base=payload.get("api_base", ""), subscriber_id=payload.get("subscriber_id", ""),
                filter_intent=payload.get("filter_intent"),
                subscription_id=payload.get("subscription_id"),
            )}
        if kind == "retire_subscription" and payload.get("subscription_id"):
            cancelled = local_store.cancel(str(payload["subscription_id"]))
            return {"ok": cancelled is not None, "retired": [cancelled] if cancelled else []}
        return {"error": "unsupported"}

    monkeypatch.setattr(cli, "_watch_request", _fake_daemon)

    # 1. Pre-existing offline author lifetime subscription is synchronized upstream on subsequent enroll_for_read:
    cfg = ResolvedRepoConfig(repo="org/sync", protocol="github", perspective="author")
    local_store.ensure(scope="pr", repo="org/sync", protocol="github", perspective="author", number=55, subscriber_id="offline-author")

    with (
        _FakeFederatedMaster(default_master_state, advertise_subscriptions=True) as default_master,
        _FakeFederatedMaster(explicit_master_state, advertise_subscriptions=True) as explicit_master,
    ):
        _write_master_json(local_state, default_master.url)
        explicit_cfg = _write_master_json(tmp_path / "explicit-cfg", explicit_master.url)

        # Synchronize pre-existing offline lifetime subscription to explicit --master-config (NOT default master):
        sync_res = enroll_for_read(
            "org/sync", 55, config=cfg, state_root=local_state, master_config=explicit_cfg,
        )
        assert sync_res["federated"] is True
        assert len(explicit_master.store.list_subscriptions(scope="pr", repo="org/sync")) == 1
        assert explicit_master.store.list_subscriptions(scope="pr", repo="org/sync")[0]["subscriber_id"] == "offline-author"
        assert len(default_master.store.list_subscriptions(scope="pr", repo="org/sync")) == 0

        # 2. Federated subscribe mirrors through running WatchDaemon AND cancel retires BOTH master and local mirror despite distinct UUIDs:
        daemon_calls.clear()
        assert cli.main([
            "subscribe", "--repo", "org/daemon-mirror", "--number", "77",
            "--scope", "pr", "--perspective", "author", "--json",
        ]) == 0
        sub_out = json.loads(capsys.readouterr().out)
        master_id = sub_out["subscription"]["subscription_id"]
        assert any(kind == "ensure_subscription" and p["repo"] == "org/daemon-mirror" for kind, p in daemon_calls)
        local_matches = local_store.list_subscriptions(repo="org/daemon-mirror", include_retired=False)
        assert len(local_matches) == 1
        assert local_matches[0]["subscription_id"] == master_id

        assert cli.main(["subscriptions", "cancel", master_id, "--json"]) == 0
        cancel_out = json.loads(capsys.readouterr().out)
        assert cancel_out["ok"] is True
        assert len(default_master.store.list_subscriptions(repo="org/daemon-mirror", include_retired=False)) == 0
        assert len(local_store.list_subscriptions(repo="org/daemon-mirror", include_retired=False)) == 0

    # 3. Concretely inferred Gitea checkout has binding_concrete=True (never silently matches a GitHub master):
    from agent_pull_requests.repo_config import resolve_repo_config

    git_bin = shutil.which("git") or "git"
    gitea_wt = tmp_path / "gitea-wt"
    gitea_wt.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=gitea_wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "remote", "add", "origin", "https://gitea.example.test/owner/sample.git"], cwd=gitea_wt, check=True, capture_output=True)  # noqa: S603
    inferred_gitea = resolve_repo_config("owner/sample", cwd=gitea_wt, home=home)
    assert inferred_gitea.protocol == "gitea"
    assert inferred_gitea.binding_concrete is True
    # 4. Round 2: malformed capability advertisement (unhashable dict in operations) never crashes discovery,
    #    and lost-response cancel retry recovers and cancels the lingering local mirror:
    from agent_pull_requests.dynamic_subscriptions_federation import supports_advertisement

    assert supports_advertisement({"protocol": DYNAMIC_SUBSCRIPTIONS_PROTOCOL, "operations": [{}]}) is False

    with _FakeFederatedMaster(tmp_path / "retry-cancel-master", advertise_subscriptions=True) as retry_master:
        retry_cfg = _write_master_json(tmp_path / "retry-cancel-cfg", retry_master.url)
        assert cli.main([
            "subscribe", "--repo", "org/retry-cancel", "--number", "88",
            "--scope", "pr", "--perspective", "author",
            "--master-config", str(retry_cfg), "--json",
        ]) == 0
        retry_id = json.loads(capsys.readouterr().out)["subscription"]["subscription_id"]
        # Simulate master committing cancellation while response was lost (local mirror remains active):
        assert retry_master.store.cancel(retry_id) is not None
        assert len(local_store.list_subscriptions(repo="org/retry-cancel", include_retired=False)) == 1
        # Retrying cancel recovers the retired descriptor from master and cancels the local mirror:
        assert cli.main([
            "subscriptions", "cancel", retry_id, "--master-config", str(retry_cfg), "--json",
        ]) == 0
        rec_out = json.loads(capsys.readouterr().out)
        assert rec_out["ok"] is True
        assert len(local_store.list_subscriptions(repo="org/retry-cancel", include_retired=False)) == 0

        # Round 3: re-subscribing (incarnation B) with the same selectors protects B's local mirror
        # when retrying cancellation of retired incarnation A:
        assert cli.main([
            "subscribe", "--repo", "org/retry-cancel", "--number", "88",
            "--scope", "pr", "--perspective", "author",
            "--master-config", str(retry_cfg), "--json",
        ]) == 0
        capsys.readouterr()
        assert len(local_store.list_subscriptions(repo="org/retry-cancel", include_retired=False)) == 1
        assert cli.main([
            "subscriptions", "cancel", retry_id, "--master-config", str(retry_cfg), "--json",
        ]) == 1
        capsys.readouterr()
        assert len(local_store.list_subscriptions(repo="org/retry-cancel", include_retired=False)) == 1

    # Round 3: refine_config_from_master normalizes public GitHub https://api.github.com alias to "":
    from types import SimpleNamespace
    from agent_pull_requests.standalone_subscriptions import refine_config_from_master

    class _FakePublicGithubClient:
        def resolve_target(self, _repo: str) -> str:
            return "pub"

        def supports_dynamic_subscriptions(self) -> bool:
            return False

        def _binding(self, _target: str) -> Any:
            return SimpleNamespace(provider="github", endpoint="https://api.github.com")

    with monkeypatch.context() as mp:
        mp.setattr(
            "agent_pull_requests.master_cli.resolve_client_for_args",
            lambda *_a, **_k: _FakePublicGithubClient(),
        )
        refined, _ = refine_config_from_master(
            SimpleNamespace(protocol=None, api_base=None, master_config=None),
            "owner/public-repo",
            ResolvedRepoConfig(repo="owner/public-repo", protocol="github", perspective="author", binding_concrete=False),
            state_root=local_state,
        )
        assert refined.protocol == "github" and refined.api_base == "" and refined.binding_concrete is True

        # Round 5: refine_config_from_master clears credentials when provider/endpoint changes:
        class _FakeGiteaMasterClient:
            def resolve_target(self, _repo: str) -> str:
                return "gt"

            def supports_dynamic_subscriptions(self) -> bool:
                return False

            def _binding(self, _target: str) -> Any:
                return SimpleNamespace(provider="gitea", endpoint="https://forge.example.test")

        mp.setattr(
            "agent_pull_requests.master_cli.resolve_client_for_args",
            lambda *_a, **_k: _FakeGiteaMasterClient(),
        )
        refined_gt, _ = refine_config_from_master(
            SimpleNamespace(protocol=None, api_base=None, master_config=None),
            "owner/gitea-repo",
            ResolvedRepoConfig(
                repo="owner/gitea-repo", protocol="github", perspective="author",
                token_command="gh auth token", token_env="GH_TOKEN", binding_concrete=False,  # noqa: S106
            ),
            state_root=local_state,
        )
        assert refined_gt.protocol == "gitea" and refined_gt.api_base == "https://forge.example.test"
        assert refined_gt.token_command == "" and refined_gt.token_env == ""

    # Round 5: CLI list and cancel replacement check follow has_more / next_offset across multiple pages:
    from agent_pull_requests.dynamic_subscriptions_cli import _list_all_master_subscriptions

    class _PagedClient:
        def __init__(self) -> None:
            self.offsets: list[int] = []

        def list_subscriptions(self, payload: dict[str, Any]) -> dict[str, Any]:
            off = int(payload.get("offset", 0))
            self.offsets.append(off)
            if off == 0:
                return {
                    "subscriptions": [{"subscription_id": "s1", "scope": "pr", "repo": "org/p", "number": 1, "protocol": "github", "api_base": "", "perspective": "author", "subscriber_id": "a"}],
                    "active_pr_targets": [{"repo": "org/p", "number": 1, "protocol": "github", "api_base": ""}],
                    "active_repo_targets": [],
                    "has_more": True,
                    "next_offset": 1,
                }
            return {
                "subscriptions": [{"subscription_id": "s2", "scope": "pr", "repo": "org/p", "number": 2, "protocol": "github", "api_base": "", "perspective": "author", "subscriber_id": "a"}],
                "active_pr_targets": [{"repo": "org/p", "number": 2, "protocol": "github", "api_base": ""}],
                "active_repo_targets": [],
                "has_more": False,
                "next_offset": None,
            }

    paged = _PagedClient()
    combined = _list_all_master_subscriptions(paged, {"include_retired": False})
    assert paged.offsets == [0, 1]
    assert [s["subscription_id"] for s in combined["subscriptions"]] == ["s1", "s2"]
    assert len(combined["active_pr_targets"]) == 2

    # Round 6 & 7: offline enrollment -> federated renewal preserves master_subscription_id so
    # cancelling the reported master ID cancels BOTH upstream and local, AND lost-response retry
    # of incarnation A while replacement B is active upstream NEVER retires B:
    with _FakeFederatedMaster(tmp_path / "translate-master", advertise_subscriptions=True) as trans_master:
        trans_cfg = _write_master_json(tmp_path / "translate-cfg", trans_master.url)
        offline = local_store.ensure(
            scope="pr", repo="org/offline", protocol="github", perspective="author", number=33, subscriber_id="off",
        )
        offline_local_id = offline["subscription"]["subscription_id"]
        # Federated renewal via `subscribe` associates local offline ID with reported master ID:
        assert cli.main([
            "subscribe", "--repo", "org/offline", "--number", "33",
            "--scope", "pr", "--perspective", "author", "--subscriber-id", "off",
            "--master-config", str(trans_cfg), "--json",
        ]) == 0
        renewed_master_id = json.loads(capsys.readouterr().out)["subscription"]["subscription_id"]
        assert renewed_master_id != offline_local_id
        # Cancelling the reported master ID cancels BOTH upstream and the offline-created local entry:
        assert cli.main(["subscriptions", "cancel", renewed_master_id, "--master-config", str(trans_cfg), "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["ok"] is True
        assert len(trans_master.store.list_subscriptions(repo="org/offline", include_retired=False)) == 0
        assert len(local_store.list_subscriptions(repo="org/offline", include_retired=False)) == 0

        # Lost-response retry safety: A is cancelled upstream (and even pruned!), replacement B
        # with identical selectors is active upstream, while A's local mirror still lingers:
        assert cli.main([
            "subscribe", "--repo", "org/incarn", "--number", "44",
            "--scope", "pr", "--perspective", "author",
            "--master-config", str(trans_cfg), "--json",
        ]) == 0
        id_a = json.loads(capsys.readouterr().out)["subscription"]["subscription_id"]
        assert trans_master.store.cancel(id_a) is not None
        # Prune A's retired record on master AND enroll replacement B with identical selectors:
        trans_master.store._subscriptions.pop(id_a, None)
        b_res = trans_master.store.ensure(
            scope="pr", repo="org/incarn", protocol="github", perspective="author", number=44,
        )
        id_b = b_res["subscription"]["subscription_id"]
        assert id_b != id_a
        # Retrying `cancel A` cleans up ONLY A's lingering local mirror and leaves B active upstream:
        assert cli.main(["subscriptions", "cancel", id_a, "--master-config", str(trans_cfg), "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["ok"] is True
        assert len(local_store.list_subscriptions(repo="org/incarn", include_retired=False)) == 0
        active_up_b = trans_master.store.list_subscriptions(repo="org/incarn", include_retired=False)
        assert len(active_up_b) == 1 and active_up_b[0]["subscription_id"] == id_b

        # Round 8 (1): lost-response cancel A -> renewal creates B (retiring local A) -> retry cancel A leaves B active on BOTH sides:
        assert cli.main([
            "subscribe", "--repo", "org/rebind", "--number", "66",
            "--scope", "pr", "--perspective", "author",
            "--master-config", str(trans_cfg), "--json",
        ]) == 0
        rb_a = json.loads(capsys.readouterr().out)["subscription"]["subscription_id"]
        assert trans_master.store.cancel(rb_a) is not None
        # Renew while old local mirror A is still active -> master issues B, local retires A and creates distinct B:
        assert cli.main([
            "subscribe", "--repo", "org/rebind", "--number", "66",
            "--scope", "pr", "--perspective", "author",
            "--master-config", str(trans_cfg), "--json",
        ]) == 0
        rb_b = json.loads(capsys.readouterr().out)["subscription"]["subscription_id"]
        assert rb_b != rb_a
        # Retrying `cancel A` MUST NOT cancel B upstream or locally:
        assert cli.main(["subscriptions", "cancel", rb_a, "--master-config", str(trans_cfg), "--json"]) == 1
        capsys.readouterr()
        assert len(trans_master.store.list_subscriptions(repo="org/rebind", include_retired=False)) == 1
        assert len(local_store.list_subscriptions(repo="org/rebind", include_retired=False)) == 1
        assert local_store.list_subscriptions(repo="org/rebind", include_retired=False)[0]["subscription_id"] == rb_b

        # Round 8 (2): older WatchDaemon ignoring subscription_id still gets master_subscription_id persisted
        # on disk and cancelled cleanly by its own local ID when cancelling the reported master ID:
        old_daemon_retired: list[str] = []

        def _older_daemon(kind: str, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            if kind == "ensure_subscription":
                # Simulate older daemon ignoring payload["subscription_id"] and minting its own UUID:
                return {"ok": True, **local_store.ensure(
                    scope=payload["scope"], repo=payload["repo"], protocol=payload["protocol"],
                    perspective=payload["perspective"], number=payload.get("number"),
                    api_base=payload.get("api_base", ""), subscriber_id=payload.get("subscriber_id", ""),
                    filter_intent=payload.get("filter_intent"),
                )}
            if kind == "retire_subscription" and payload.get("subscription_id"):
                sid = str(payload["subscription_id"])
                old_daemon_retired.append(sid)
                cancelled = local_store.cancel(sid)
                return {"ok": cancelled is not None, "retired": [cancelled] if cancelled else []}
            return {"error": "unsupported"}

        with monkeypatch.context() as mp_old:
            mp_old.setattr(cli, "_watch_request", _older_daemon)
            assert cli.main([
                "subscribe", "--repo", "org/old-daemon", "--number", "99",
                "--scope", "pr", "--perspective", "author",
                "--master-config", str(trans_cfg), "--json",
            ]) == 0
            old_master_id = json.loads(capsys.readouterr().out)["subscription"]["subscription_id"]
            local_store.reload()
            local_entries = local_store.list_subscriptions(repo="org/old-daemon", include_retired=False)
            assert len(local_entries) == 1
            old_local_id = local_entries[0]["subscription_id"]
            assert old_local_id != old_master_id
            assert local_entries[0]["master_subscription_id"] == old_master_id
            # Cancelling by reported master ID retires upstream AND instructs older daemon to stop old_local_id:
            assert cli.main(["subscriptions", "cancel", old_master_id, "--master-config", str(trans_cfg), "--json"]) == 0
            assert json.loads(capsys.readouterr().out)["ok"] is True
            assert old_local_id in old_daemon_retired
            assert len(trans_master.store.list_subscriptions(repo="org/old-daemon", include_retired=False)) == 0
            assert len(local_store.list_subscriptions(repo="org/old-daemon", include_retired=False)) == 0
