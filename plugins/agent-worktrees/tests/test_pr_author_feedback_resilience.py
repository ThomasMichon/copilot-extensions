"""Resilience, concurrency, outage, and credential-loss tests for PR feedback."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from agent_worktrees import pr_author_feedback, providers
from agent_worktrees.providers import gitea as gitea_mod, gitea_feedback
from agent_worktrees.providers import github as github_mod, github_feedback
from test_pr_author_feedback import (
    GH_REPO,
    GITEA_REPO,
    HEAD_SHA,
    _GiteaBackend,
    _GitHubBackend,
    _http,
    _make_config,
)


def test_gitea_preserves_case_sensitive_deployment_path_in_ledger_identity(tmp_path: Path) -> None:
    backend = _GiteaBackend()
    prov = gitea_mod.GiteaProvider()

    first = gitea_feedback.post_comment(
        prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="path-case-op", body="Same body",
        api_base="https://Gitea.Local/Team", token="gitea-secret",
        state_dir=tmp_path, curl_runner=backend.curl,
    )
    assert first["ok"] is True
    assert len(backend.writes) == 1

    # Different scheme/host case with identical path reconciles without another write.
    reconciled = gitea_feedback.post_comment(
        prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="path-case-op", body="Same body",
        api_base="HTTPS://gitea.local/Team/", token="gitea-secret",
        state_dir=tmp_path, curl_runner=backend.curl,
    )
    assert reconciled["ok"] is True
    assert reconciled["reconciled"] is True
    assert len(backend.writes) == 1

    # Different path case (/team vs /Team) must conflict rather than returning /Team's receipt.
    conflict = gitea_feedback.post_comment(
        prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="path-case-op", body="Same body",
        api_base="https://gitea.local/team", token="gitea-secret",
        state_dir=tmp_path, curl_runner=backend.curl,
    )
    assert conflict["ok"] is False
    assert conflict["reason"] == "operation-conflict"
    assert conflict["actions"]["comment"]["status"] == "not-attempted"
    assert len(backend.writes) == 1


def test_failed_original_readback_does_not_overwrite_verified_replay(tmp_path: Path) -> None:
    # GitHub overlapping original + replay race.
    gh_backend = _GitHubBackend()
    gh_prov = github_mod.GitHubProvider()
    triggered_gh = False

    def racing_gh_runner(
        args: list[str], *, env: dict[str, str] | None = None,
        input_text: str | None = None, **kw: Any,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal triggered_gh
        path = args[-1]
        if "-X" in args:
            method = args[args.index("-X") + 1]
            if method == "GET" and path.startswith(f"repos/{GH_REPO}/issues/comments/") and not triggered_gh:
                triggered_gh = True
                replay = github_feedback.post_comment(
                    gh_prov, GH_REPO, 7,
                    expected_head=HEAD_SHA, operation_id="race-gh-1", body="Race body",
                    token="tok", state_dir=tmp_path, runner=gh_backend.runner,
                )
                assert replay["ok"] is True
                assert replay["reconciled"] is True
                return subprocess.CompletedProcess(
                    args, 1, _http(503, {"message": "late readback failure"}), "",
                )
        return gh_backend.runner(args, env=env, input_text=input_text, **kw)

    gh_orig = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="race-gh-1", body="Race body",
        token="tok", state_dir=tmp_path, runner=racing_gh_runner,
    )
    assert gh_orig["ok"] is True
    assert gh_orig["receipt"]["id"] == 100
    assert len(gh_backend.writes) == 1

    # Gitea overlapping original + replay race.
    gt_backend = _GiteaBackend()
    gt_prov = gitea_mod.GiteaProvider()
    triggered_gt = False

    def racing_gt_curl(
        method: str, url: str, token: str, *, payload: dict[str, Any] | None = None,
    ) -> tuple[int, str]:
        nonlocal triggered_gt
        if method == "GET" and f"/api/v1/repos/{GITEA_REPO}/issues/comments/" in url and not triggered_gt:
            triggered_gt = True
            replay = gitea_feedback.post_comment(
                gt_prov, GITEA_REPO, 9,
                expected_head=HEAD_SHA, operation_id="race-gt-1", body="Race body",
                api_base="https://gitea.local", token="gitea-secret",
                state_dir=tmp_path, curl_runner=gt_backend.curl,
            )
            assert replay["ok"] is True
            assert replay["reconciled"] is True
            return 503, json.dumps({"message": "late readback failure"})
        return gt_backend.curl(method, url, token, payload=payload)

    gt_orig = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="race-gt-1", body="Race body",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=racing_gt_curl,
    )
    assert gt_orig["ok"] is True
    assert gt_orig["receipt"]["id"] == 500
    assert len(gt_backend.writes) == 1


def test_retry_during_preflight_outage_preserves_consumed_uncertainty_and_conflicts(
    tmp_path: Path,
) -> None:
    gh_backend = _GitHubBackend()
    gh_backend.drop_write_response = True
    gh_prov = github_mod.GitHubProvider()

    first_gh = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="outage-gh-1", body="Once",
        token="tok", state_dir=tmp_path, runner=gh_backend.runner,
    )
    assert first_gh["actions"]["comment"]["status"] == "unknown"
    assert len(gh_backend.writes) == 1

    def gh_outage(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise OSError("github unreachable")

    retry_gh = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="outage-gh-1", body="Once",
        token="tok", state_dir=tmp_path, runner=gh_outage,
    )
    assert retry_gh["ok"] is False
    assert retry_gh["reconciled"] is True
    assert retry_gh["actions"]["comment"]["status"] == "unknown"
    assert retry_gh["reason"] != "preflight-refused"

    conflict_gh = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="outage-gh-1", body="Different",
        token="tok", state_dir=tmp_path, runner=gh_outage,
    )
    assert conflict_gh["reason"] == "operation-conflict"
    assert conflict_gh["actions"]["comment"]["status"] == "not-attempted"

    gt_backend = _GiteaBackend()
    gt_backend.readback_fail_once = True
    gt_prov = gitea_mod.GiteaProvider()

    first_gt = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="outage-gt-1", body="Once",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_backend.curl,
    )
    assert first_gt["actions"]["comment"]["status"] == "unknown"
    assert first_gt["receipt"]["id"] == 500

    def gt_outage(
        method: str, url: str, token: str, *, payload: dict[str, Any] | None = None,
    ) -> tuple[int, str]:
        return 503, json.dumps({"message": "gitea down"})

    retry_gt = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="outage-gt-1", body="Once",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_outage,
    )
    assert retry_gt["ok"] is False
    assert retry_gt["reconciled"] is True
    assert retry_gt["actions"]["comment"]["status"] == "unknown"
    assert retry_gt["receipt"]["id"] == 500
    assert retry_gt["reason"] != "preflight-refused"

    conflict_gt = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="outage-gt-1", body="Different",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_outage,
    )
    assert conflict_gt["reason"] == "operation-conflict"
    assert conflict_gt["actions"]["comment"]["status"] == "not-attempted"

    # Confirmed write followed by outage replay preserves ok=True + receipt and attaches refresh error.
    gh_backend2 = _GitHubBackend()
    gh_confirmed = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="confirmed-outage-gh", body="Confirmed body",
        token="tok", state_dir=tmp_path, runner=gh_backend2.runner,
    )
    assert gh_confirmed["ok"] is True
    gh_confirmed_replay = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="confirmed-outage-gh", body="Confirmed body",
        token="tok", state_dir=tmp_path, runner=gh_outage,
    )
    assert gh_confirmed_replay["ok"] is True
    assert gh_confirmed_replay["reconciled"] is True
    assert gh_confirmed_replay["actions"]["comment"]["status"] == "confirmed"
    assert gh_confirmed_replay["receipt"]["id"] == 100
    assert "github unreachable" in gh_confirmed_replay["reconciliation_error"]

    gt_backend2 = _GiteaBackend()
    gt_confirmed = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="confirmed-outage-gt", body="Confirmed body",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_backend2.curl,
    )
    assert gt_confirmed["ok"] is True
    gt_confirmed_replay = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="confirmed-outage-gt", body="Confirmed body",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_outage,
    )
    assert gt_confirmed_replay["ok"] is True
    assert gt_confirmed_replay["reconciled"] is True
    assert gt_confirmed_replay["actions"]["comment"]["status"] == "confirmed"
    assert gt_confirmed_replay["receipt"]["id"] == 500
    assert gt_confirmed_replay["reconciliation_error"]

    # Partial preflight failure: GraphQL viewer resolves a DIFFERENT actor, then PR read fails -> operation-conflict.
    def gh_other_actor_pr_down(
        args: list[str], *, env: dict[str, str] | None = None,
        input_text: str | None = None, **_: Any,
    ) -> subprocess.CompletedProcess[str]:
        if "graphql" in args:
            return subprocess.CompletedProcess(
                args, 0, json.dumps({"data": {"viewer": {"login": "other-actor"}}}), "",
            )
        raise OSError("PR read outage")

    gh_actor_conflict = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="confirmed-outage-gh", body="Confirmed body",
        token="tok", state_dir=tmp_path, runner=gh_other_actor_pr_down,
    )
    assert gh_actor_conflict["ok"] is False
    assert gh_actor_conflict["reason"] == "operation-conflict"
    assert gh_actor_conflict["actions"]["comment"]["status"] == "not-attempted"

    def gt_other_actor_pr_down(
        method: str, url: str, token: str, *, payload: dict[str, Any] | None = None,
    ) -> tuple[int, str]:
        if url.endswith("/api/v1/user"):
            return 200, json.dumps({"login": "bob"})
        return 503, json.dumps({"message": "PR read outage"})

    gt_actor_conflict = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="confirmed-outage-gt", body="Confirmed body",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_other_actor_pr_down,
    )
    assert gt_actor_conflict["ok"] is False
    assert gt_actor_conflict["reason"] == "operation-conflict"
    assert gt_actor_conflict["actions"]["comment"]["status"] == "not-attempted"


def test_credential_loss_during_replay_preserves_ledger_state_and_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh_backend = _GitHubBackend()
    gh_prov = github_mod.GitHubProvider()
    gt_backend = _GiteaBackend()
    gt_prov = gitea_mod.GiteaProvider()

    gt_ok = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="cred-gt-1", body="Saved Gitea",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_backend.curl,
    )
    assert gt_ok["ok"] is True

    gh_backend.drop_write_response = True
    gh_unk = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="cred-gh-1", body="Uncertain GitHub",
        token="tok", state_dir=tmp_path, runner=gh_backend.runner,
    )
    assert gh_unk["actions"]["comment"]["status"] == "unknown"

    def _cred_boom(_repo: str, _prcfg: Any) -> str | None:
        raise RuntimeError("vault unreachable")

    monkeypatch.setattr(providers, "account_token_for_slug", _cred_boom)

    gt_cfg = _make_config("gitea", GITEA_REPO, api_base="https://gitea.local")
    gt_replay = pr_author_feedback.post_comment(
        gt_cfg, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="cred-gt-1", body="Saved Gitea",
        state_dir=tmp_path,
    )
    assert gt_replay["ok"] is True
    assert gt_replay["reconciled"] is True
    assert gt_replay["receipt"]["id"] == 500
    assert "vault unreachable" in gt_replay["reconciliation_error"]

    gt_conflict = pr_author_feedback.post_comment(
        gt_cfg, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="cred-gt-1", body="Different Gitea",
        state_dir=tmp_path,
    )
    assert gt_conflict["reason"] == "operation-conflict"
    assert gt_conflict["actions"]["comment"]["status"] == "not-attempted"

    gh_cfg = _make_config("github", GH_REPO)
    gh_replay = pr_author_feedback.post_comment(
        gh_cfg, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="cred-gh-1", body="Uncertain GitHub",
        state_dir=tmp_path,
    )
    assert gh_replay["ok"] is False
    assert gh_replay["reconciled"] is True
    assert gh_replay["actions"]["comment"]["status"] == "unknown"
    assert "vault unreachable" in gh_replay["reconciliation_error"]

    gt_fresh = pr_author_feedback.post_comment(
        gt_cfg, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="cred-gt-fresh", body="Never sent",
        state_dir=tmp_path,
    )
    assert gt_fresh["ok"] is False
    assert gt_fresh["reason"] == "preflight-refused"
    assert gt_fresh["actions"]["comment"]["status"] == "not-attempted"


def test_github_app_installation_token_and_operation_id_sharded_ledgers(tmp_path: Path) -> None:
    # _GitHubBackend returns HTTP 403 on GET /user, proving GitHub App installation tokens
    # succeed via GraphQL viewer.login without touching /user.
    app_backend = _GitHubBackend(actor_login="facility-app[bot]")
    gh_prov = github_mod.GitHubProvider()

    r1 = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="shard-op-a", body="App comment A",
        token="ghs_installation", state_dir=tmp_path, runner=app_backend.runner,
    )
    assert r1["ok"] is True
    assert r1["actor"] == "facility-app[bot]"

    r2 = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="shard-op-b", body="App comment B",
        token="ghs_installation", state_dir=tmp_path, runner=app_backend.runner,
    )
    assert r2["ok"] is True

    # Distinct operation IDs occupy distinct sharded ledger files (no shared monolithic file).
    ledger_files = sorted(p.name for p in tmp_path.glob("feedback-op-*.json"))
    assert len(ledger_files) == 2
    assert not (tmp_path / "feedback-operations.json").exists()


def test_readback_author_mismatch_reports_unknown_retaining_receipt(tmp_path: Path) -> None:
    # Account switches between preflight (alice) and POST/readback (bob) for both comment and review.
    gh_backend = _GitHubBackend(actor_login="alice")
    gh_backend.readback_author_override = "bob"
    gh_prov = github_mod.GitHubProvider()

    c_res = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="acct-switch-c", body="Comment under switched auth",
        token=None, state_dir=tmp_path, runner=gh_backend.runner,
    )
    assert c_res["ok"] is False
    assert c_res["actions"]["comment"]["status"] == "unknown"
    assert c_res["receipt"]["id"] == 100
    assert "bound actor" in c_res["error"]

    r_res = github_feedback.submit_review(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="acct-switch-r", event="APPROVED", body="",
        token=None, state_dir=tmp_path, runner=gh_backend.runner,
    )
    assert r_res["ok"] is False
    assert r_res["actions"]["review"]["status"] == "unknown"
    assert r_res["receipt"]["id"] == 101
    assert "bound actor" in r_res["error"]
