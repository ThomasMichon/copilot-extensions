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


@pytest.mark.parametrize("provider_name", ["github", "gitea"])
def test_non_ado_pr_review_rejects_mismatched_expected_head(
    pr_repo: tuple[Any, str, Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    provider_name: str,
) -> None:
    from agent_worktrees import providers
    from agent_worktrees.providers.base import PullResult

    config, wid, _wt, _ = pr_repo
    pr_cfg = replace(config.default_repo.pr, provider=provider_name)
    repo_cfg = replace(config.default_repo, pr=pr_cfg)
    cfg_for_provider = replace(config, repos={k: repo_cfg for k in config.repos})
    pr_ops.set_pr(wid, number=7, state="open", provider=provider_name)

    class _Prov:
        name = provider_name

        def get_pull(
            self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        ) -> PullResult:
            return PullResult(number=number, state="open", head_sha="b" * 40)

        def submit_review(
            self, repo: str, number: int, *, event: str, body: str = "",
            api_base: str = "", token: str | None = None,
        ) -> str:
            pytest.fail("submit_review must not run when live head mismatches expected_head")

    monkeypatch.setattr(providers, "get_provider", lambda _name: _Prov())
    monkeypatch.setattr(providers, "account_token_for_slug", lambda _repo, _prcfg: "tok")

    res = pr_reviewer_ops.pr_review(
        wid, event="APPROVED", body="LGTM", config=cfg_for_provider, expected_head="a" * 40,
    )
    assert res["has_pr"] is True
    assert "head moved" in res["error"]


@pytest.mark.parametrize("provider_name", ["github", "gitea"])
def test_non_ado_pr_review_fails_closed_when_live_head_unavailable(
    pr_repo: tuple[Any, str, Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    provider_name: str,
) -> None:
    from agent_worktrees import providers
    from agent_worktrees.providers.base import ProviderError, PullResult

    config, wid, _wt, _ = pr_repo
    pr_cfg = replace(config.default_repo.pr, provider=provider_name)
    repo_cfg = replace(config.default_repo, pr=pr_cfg)
    cfg_for_provider = replace(config, repos={k: repo_cfg for k in config.repos})
    pr_ops.set_pr(wid, number=7, state="open", provider=provider_name)

    class _EmptyHeadProv:
        name = provider_name

        def get_pull(
            self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        ) -> PullResult:
            return PullResult(number=number, state="open", head_sha="")

        def submit_review(
            self, repo: str, number: int, *, event: str, body: str = "",
            api_base: str = "", token: str | None = None,
        ) -> str:
            pytest.fail("submit_review must not run when live head is empty")

    monkeypatch.setattr(providers, "get_provider", lambda _name: _EmptyHeadProv())
    monkeypatch.setattr(providers, "account_token_for_slug", lambda _repo, _prcfg: "tok")

    res_empty = pr_reviewer_ops.pr_review(
        wid, event="APPROVED", config=cfg_for_provider, expected_head="a" * 40,
    )
    assert "head moved" in res_empty["error"]

    class _FailingProv:
        name = provider_name

        def get_pull(
            self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        ) -> PullResult:
            raise ProviderError("live head lookup failed")

        def submit_review(
            self, repo: str, number: int, *, event: str, body: str = "",
            api_base: str = "", token: str | None = None,
        ) -> str:
            pytest.fail("submit_review must not run when get_pull raises")

    monkeypatch.setattr(providers, "get_provider", lambda _name: _FailingProv())
    res_err = pr_reviewer_ops.pr_review(
        wid, event="APPROVED", config=cfg_for_provider, expected_head="a" * 40,
    )
    assert "live head lookup failed" in res_err["error"]


@pytest.mark.parametrize("provider_name", ["github", "gitea"])
def test_non_ado_pr_review_allows_matching_expected_head(
    pr_repo: tuple[Any, str, Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    provider_name: str,
) -> None:
    from agent_worktrees import providers
    from agent_worktrees.providers.base import PullResult

    config, wid, _wt, _ = pr_repo
    pr_cfg = replace(config.default_repo.pr, provider=provider_name)
    repo_cfg = replace(config.default_repo, pr=pr_cfg)
    cfg_for_provider = replace(config, repos={k: repo_cfg for k in config.repos})
    pr_ops.set_pr(wid, number=7, state="open", provider=provider_name)
    submitted: list[tuple[str, int, str, str]] = []

    class _Prov:
        name = provider_name

        def get_pull(
            self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        ) -> PullResult:
            return PullResult(number=number, state="open", head_sha="a" * 40)

        def submit_review(
            self, repo: str, number: int, *, event: str, body: str = "",
            api_base: str = "", token: str | None = None,
        ) -> str:
            submitted.append((repo, number, event, body))
            return ""

    monkeypatch.setattr(providers, "get_provider", lambda _name: _Prov())
    monkeypatch.setattr(providers, "account_token_for_slug", lambda _repo, _prcfg: "tok")

    res = pr_reviewer_ops.pr_review(
        wid, event="APPROVED", body="LGTM", config=cfg_for_provider, expected_head="A" * 40,
    )
    assert "error" not in res
    assert len(submitted) == 1
    assert submitted[0][1:] == (7, "APPROVED", "LGTM")


def test_selected_publication_rejects_expected_head_when_binding_lacks_support(
    pr_repo: tuple[Any, str, Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse

    from agent_worktrees import config as aw_cfg
    from agent_worktrees import output, pr_selected_publication
    from agent_worktrees.pr_selected_publication import PROTOCOL

    config, wid, _wt, _ = pr_repo
    pr_ops.set_pr(wid, number=7, state="open", provider="gitea")
    monkeypatch.setattr(aw_cfg, "load_config", lambda *_a, **_k: config)

    class _LegacyBinding:
        protocol = PROTOCOL
        phase = "submit"

        def execute(
            self, *, worktree_id: str, target: dict[str, Any] | None,
            command: str, body: str, event: str,
        ) -> dict[str, Any]:
            pytest.fail("unsupported selected publication must not execute with expected_head")

    direct = pr_reviewer_ops.pr_review(
        wid, event="APPROVED", body="LGTM", config=config,
        publication=_LegacyBinding(), expected_head="a" * 40,
    )
    assert "expected_head" in direct["error"]
    assert direct["publication"]["phase"] == "unresolved"

    args = argparse.Namespace(
        worktree_id=wid, event="APPROVED", body="LGTM",
        expected_head="a" * 40, json=True, config=None,
    )
    with output.capture_json_output() as stream:
        rc = pr_selected_publication.run(args, _LegacyBinding(), command="pr-review")
    assert rc == 1
    assert "expected_head" in stream.getvalue()


def test_selected_publication_run_propagates_expected_head_to_aware_binding(
    pr_repo: tuple[Any, str, Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse

    from agent_worktrees import config as aw_cfg
    from agent_worktrees import output, pr_selected_publication
    from agent_worktrees.pr_selected_publication import PROTOCOL

    config, wid, _wt, _ = pr_repo
    pr_ops.set_pr(wid, number=7, state="open", provider="gitea")
    monkeypatch.setattr(aw_cfg, "load_config", lambda *_a, **_k: config)
    seen: list[str] = []

    class _AwareBinding:
        protocol = PROTOCOL
        phase = "submit"

        def execute(
            self, *, worktree_id: str, target: dict[str, Any] | None,
            command: str, body: str, event: str, expected_head: str = "",
        ) -> dict[str, Any]:
            seen.append(expected_head)
            if expected_head.casefold() != ("a" * 40):
                raise ValueError("selected review head mismatch")
            return {"has_pr": True, "number": 7, "publication": {"phase": "submit"}}

    args_bad = argparse.Namespace(
        worktree_id=wid, event="APPROVED", body="LGTM",
        expected_head="b" * 40, json=True, config=None,
    )
    with output.capture_json_output() as stream_bad:
        rc_bad = pr_selected_publication.run(args_bad, _AwareBinding(), command="pr-review")
    assert rc_bad == 1
    assert "head mismatch" in stream_bad.getvalue()

    args_ok = argparse.Namespace(
        worktree_id=wid, event="APPROVED", body="LGTM",
        expected_head="a" * 40, json=True, config=None,
    )
    with output.capture_json_output() as stream_ok:
        rc_ok = pr_selected_publication.run(args_ok, _AwareBinding(), command="pr-review")
    assert rc_ok == 0, stream_ok.getvalue()
    assert seen == ["b" * 40, "a" * 40]
