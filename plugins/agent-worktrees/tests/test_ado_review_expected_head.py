"""Regression tests for expected-head protection on legacy Azure DevOps reviews."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from agent_worktrees import pr_ops, pr_reviewer_ops
from agent_worktrees.pr_contract import PRSnapshot
from agent_worktrees.providers import azure_devops


def test_legacy_ado_review_requires_expected_head(
    pr_repo: tuple[Any, str, Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import providers

    config, wid, _wt, _ = pr_repo
    ado_pr = replace(
        config.default_repo.pr,
        provider="azure-devops",
        api_base="https://dev.azure.com/example",
    )
    ado_repo = replace(config.default_repo, pr=ado_pr)
    ado_cfg = replace(config, repos={k: ado_repo for k in config.repos})
    pr_ops.set_pr(wid, number=7, state="open", provider="azure-devops")

    monkeypatch.setattr(
        providers, "get_provider", lambda _name: pytest.fail("must refuse before provider"),
    )
    res = pr_reviewer_ops.pr_review(wid, event="APPROVED", config=ado_cfg)
    assert res["has_pr"] is True
    assert "expected_head" in res["error"]


def test_ado_submit_review_rejects_changed_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prov = azure_devops.AzureDevOpsProvider()
    seen_verify: list[bool] = []

    def fake_snapshot(*_a: Any, **kw: Any) -> PRSnapshot:
        seen_verify.append(bool(kw.get("verify_target")))
        return PRSnapshot(pr_state="open", head_sha="b" * 40)

    monkeypatch.setattr(prov, "get_snapshot", fake_snapshot)
    monkeypatch.setattr(
        prov, "post_comment", lambda *_a, **_k: pytest.fail("must not comment on moved head"),
    )
    monkeypatch.setattr(
        azure_devops, "run_cli", lambda *_a, **_k: pytest.fail("must not vote on moved head"),
    )

    err = prov.submit_review(
        "Proj/Repo",
        7,
        event="APPROVED",
        body="LGTM",
        api_base="https://dev.azure.com/example",
        expected_head="a" * 40,
    )
    assert "head moved" in err
    assert seen_verify == [True]


def test_cmd_pr_review_forwards_expected_head(
    pr_repo: tuple[Any, str, Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse

    from agent_worktrees import config as aw_cfg
    from agent_worktrees import pr_state_cli

    config, wid, _wt, _ = pr_repo
    captured: dict[str, Any] = {}

    def fake_pr_review(worktree_id: str, **kw: Any) -> dict[str, Any]:
        captured["worktree_id"] = worktree_id
        captured.update(kw)
        return {"has_pr": True, "number": 7, "repo": "Proj/Repo", "event": "APPROVED"}

    monkeypatch.setattr(pr_reviewer_ops, "pr_review", fake_pr_review)
    monkeypatch.setattr(aw_cfg, "load_config", lambda *_a, **_k: config)
    args = argparse.Namespace(
        worktree_id=wid,
        event="APPROVED",
        body="LGTM",
        expected_head="a" * 40,
        json=True,
        config=None,
    )
    rc = pr_state_cli.cmd_pr_review(args)
    assert rc == 0
    assert captured["expected_head"] == "a" * 40
