"""Strict shadow_only validation and native-CLI frontend preflight tests."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import native_cli, worktree_author
from agent_pull_requests.repo_config import ResolvedRepoConfig
from agent_pull_requests.shadow_only import (
    SHADOW_ONLY_ENV,
    SHADOW_ONLY_ERROR_CODE,
    parse_shadow_only_flag,
)


def test_parse_shadow_only_flag_rejects_explicit_none_and_non_bools() -> None:
    assert parse_shadow_only_flag(False) is False
    assert parse_shadow_only_flag(True) is True
    for bad in (None, 0, 1, "", "true", "false"):
        with pytest.raises(ValueError, match="shadow_only must be a boolean"):
            parse_shadow_only_flag(bad)


def test_resolved_repo_config_validates_shadow_only_boolean_on_construction() -> None:
    cfg = ResolvedRepoConfig(repo="org/app", protocol="github", perspective="reviewer")
    assert cfg.shadow_only is False
    for bad in (None, 0, 1, "", "true"):
        with pytest.raises(ValueError, match="shadow_only must be a boolean"):
            ResolvedRepoConfig(
                repo="org/app",
                protocol="github",
                perspective="reviewer",
                shadow_only=bad,  # type: ignore[arg-type]
            )


@pytest.mark.parametrize(
    "cmd,extra",
    [
        ("close", {"number": 5, "expected_head": "a" * 40, "operation_id": "op-close", "reason": "done"}),
        ("ready", {"number": 5}),
        ("update", {"number": 5, "title": "New title"}),
        ("nudge", {"number": 5, "reviewer": ["bob"]}),
        ("resolve-thread", {"number": 5, "thread": "t1", "expected_head": "a" * 40, "operation_id": "op-rt"}),
        ("reopen-thread", {"number": 5, "thread": "t1", "expected_head": "a" * 40, "operation_id": "op-ro"}),
        ("create", {"head": "feat/x", "title": "T", "key": "k-create", "no_open": False}),
        ("merge", {"number": 5, "now": True, "key": "k-merge"}),
    ],
)
def test_native_cli_preflights_all_native_mutations_before_dispatch_and_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cmd: str,
    extra: dict[str, Any],
) -> None:
    """Frontend preflight blocks all native mutations even against an older Worktrees peer."""
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    cfg_file = tmp_path / "repos.yaml"
    cfg_file.write_text(
        "repos:\n"
        "  app:\n"
        "    pr:\n"
        "      provider: github\n"
        "      repository: octo/app\n"
        "      shadow_only: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        worktree_author,
        "resolve_worktrees_prefix",
        lambda *_a, **_k: ["/fake/agent-worktrees"],
    )
    monkeypatch.setattr(
        worktree_author,
        "run_command",
        lambda *_a, **_k: pytest.fail("shadow_only frontend preflight must block before Worktrees dispatch"),
    )

    from agent_pull_requests import cli_idempotency

    monkeypatch.setattr(
        cli_idempotency,
        "run_keyed_native_mutation",
        lambda *_a, **_k: pytest.fail("shadow_only frontend preflight must block before ledger admission"),
    )

    ns_kwargs: dict[str, Any] = {
        "command": cmd,
        "repo": "octo/app",
        "number": extra.get("number"),
        "config": str(cfg_file),
        "json": True,
        "out_format": None,
        "dry_run": False,
        "push": False,
        "workspace": None,
        "head": extra.get("head"),
        "expected_head": extra.get("expected_head"),
        "expected_branch": None,
        "operation_id": extra.get("operation_id"),
        "no_open": extra.get("no_open", False),
        "key": extra.get("key"),
        "title": extra.get("title"),
        "body": None,
        "body_file": None,
        "reviewer": extra.get("reviewer"),
        "work_item": None,
        "thread": extra.get("thread"),
        "expected_candidate": extra.get("expected_candidate", "cand-1"),
        "expected_thread": extra.get("expected_thread", "fp-1"),
        "reason": extra.get("reason"),
        "now": extra.get("now", False),
        "claimant_dir": None,
    }
    rc = native_cli.run(argparse.Namespace(**ns_kwargs))
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert SHADOW_ONLY_ERROR_CODE in out["error"]


@pytest.mark.parametrize("cmd", ["comment", "review", "ready", "nudge"])
def test_native_cli_worktree_fallback_preflights_before_worktree_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cmd: str,
) -> None:
    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    monkeypatch.setattr(
        worktree_author,
        "run_worktree_simple",
        lambda *_a, **_k: pytest.fail("worktree-mode fallback must refuse before run_worktree_simple"),
    )
    ns = argparse.Namespace(
        command=cmd,
        repo=None,
        number=None,
        config=None,
        json=True,
        out_format=None,
        dry_run=False,
        push=False,
        workspace=None,
        head=None,
        expected_head=None,
        expected_branch=None,
        operation_id=None,
        event="APPROVED",
        body="note",
        body_file=None,
        claimant_dir=None,
    )
    rc = native_cli.run(ns)
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert SHADOW_ONLY_ERROR_CODE in out["error"]


def test_native_cli_update_with_push_and_metadata_preflights_before_push(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    cfg_file = tmp_path / "repos.yaml"
    cfg_file.write_text(
        "repos:\n  app:\n    pr:\n      provider: github\n      repository: octo/app\n      shadow_only: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        worktree_author,
        "run_worktree_push_captured",
        lambda *_a, **_k: pytest.fail("shadow_only update --push with metadata must refuse before pushing"),
    )
    ns = argparse.Namespace(
        command="update",
        repo="octo/app",
        number=7,
        config=str(cfg_file),
        json=True,
        out_format=None,
        dry_run=False,
        push=True,
        title="Updated",
        body=None,
        body_file=None,
        reviewer=None,
        work_item=None,
        workspace=None,
        head=None,
        expected_head=None,
        expected_branch=None,
        operation_id=None,
        claimant_dir=None,
    )
    rc = native_cli.run(ns)
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert SHADOW_ONLY_ERROR_CODE in out["error"]


def test_complete_stays_unblocked_and_remote_url_config_and_active_pr_resolve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1) Local post-merge `complete` is allowed even when AGENT_PULL_REQUESTS_SHADOW_ONLY=1.
    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    called_complete: list[str] = []

    def _record_complete(args: argparse.Namespace, **_k: Any) -> int:
        called_complete.append(str(args.command))
        return 0

    monkeypatch.setattr(worktree_author, "run_worktree_simple", _record_complete)
    ns_complete = argparse.Namespace(
        command="complete",
        repo=None,
        number=None,
        config=None,
        json=True,
        out_format=None,
        dry_run=False,
        push=False,
        workspace=None,
        head=None,
        expected_head=None,
        expected_branch=None,
        operation_id=None,
        claimant_dir=None,
    )
    assert native_cli.run(ns_complete) == 0
    assert called_complete == ["complete"]

    # 2) Explicit Worktrees config keyed by project name + remote_url (no pr.repository)
    #    is honored when worktree-mode command omits --repo and resolves active PR destination.
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    cfg_file = tmp_path / "wt-config.yaml"
    cfg_file.write_text(
        "repos:\n"
        "  my-project:\n"
        "    remote_url: https://github.com/octo/foreign-shadow.git\n"
        "    pr:\n"
        "      provider: github\n"
        "      shadow_only: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        worktree_author,
        "resolve_worktrees_prefix",
        lambda *_a, **_k: ["/fake/agent-worktrees"],
    )
    monkeypatch.setattr(
        worktree_author,
        "resolve_active_pr",
        lambda *_a, **_k: ("octo/foreign-shadow", 99),
    )
    monkeypatch.setattr(
        worktree_author,
        "run_worktree_simple",
        lambda *_a, **_k: pytest.fail("worktree-mode review targeting foreign shadow repo must refuse"),
    )
    ns_rev = argparse.Namespace(
        command="review",
        repo=None,
        number=None,
        config=str(cfg_file),
        json=True,
        out_format=None,
        dry_run=False,
        push=False,
        workspace=None,
        head=None,
        expected_head=None,
        expected_branch=None,
        operation_id=None,
        event="APPROVED",
        body="lgtm",
        body_file=None,
        claimant_dir=None,
    )
    assert native_cli.run(ns_rev) == 1
    out = json.loads(capsys.readouterr().out)
    assert SHADOW_ONLY_ERROR_CODE in out["error"]


def test_encoded_ado_slug_explicit_false_worker_policy_and_zero_extra_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests.shadow_only import (
        _slug_from_remote_url,
        preflight_native_mutation,
        resolve_local_shadow_only,
    )

    # 1) Encoded ADO remote URL decodes cleanly to match native target slug.
    assert _slug_from_remote_url(
        "https://dev.azure.com/contoso/Project%20Space/_git/Repository%20Name",
    ) == "Project Space/Repository Name"

    # 2) Explicit worker config with shadow_only: false is authoritative (does not fall through).
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    worker_cfg = tmp_path / "worker.yaml"
    worker_cfg.write_text(
        "repos:\n"
        "  pr-worker:\n"
        "    pr:\n"
        "      provider: github\n"
        "      repository: octo/app\n"
        "      shadow_only: false\n",
        encoding="utf-8",
    )
    from agent_pull_requests import repo_config

    monkeypatch.setattr(
        repo_config,
        "resolve_repo_config",
        lambda *_a, **_k: pytest.fail("explicit worker config match must not fall through to host discovery"),
    )
    ns_worker = argparse.Namespace(repo="octo/app", config=str(worker_cfg), claimant_dir=None)
    assert resolve_local_shadow_only(ns_worker) == ("github", False)

    # 3) Common default-off worktree write spawns ZERO extra pr-status subprocesses.
    monkeypatch.setattr(
        worktree_author,
        "resolve_active_pr",
        lambda *_a, **_k: pytest.fail("default-off worktree write must not spawn extra pr-status subprocess"),
    )
    monkeypatch.setattr(
        repo_config,
        "resolve_repo_config",
        lambda *_a, **_k: ResolvedRepoConfig(repo="octo/app", protocol="github", perspective="reviewer", shadow_only=False),
    )
    ns_default = argparse.Namespace(
        command="review", repo=None, config=None, dry_run=False, claimant_dir=None, event="APPROVED",
    )
    preflight_native_mutation(ns_default, launch=["/fake/agent-worktrees"])

    # 4) Ordinary --config overlay omitting shadow_only still inherits repo's shadow_only: true.
    overlay_cfg = tmp_path / "overlay.yaml"
    overlay_cfg.write_text(
        "repos:\n"
        "  app:\n"
        "    pr:\n"
        "      provider: github\n"
        "      repository: octo/app\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        repo_config,
        "resolve_repo_config",
        lambda *_a, **_k: ResolvedRepoConfig(repo="octo/app", protocol="github", perspective="reviewer", shadow_only=True),
    )
    ns_overlay = argparse.Namespace(repo="octo/app", config=str(overlay_cfg), claimant_dir=None)
    assert resolve_local_shadow_only(ns_overlay) == ("github", True)


def test_worktree_create_and_merge_enforce_shadow_only_preflight(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    monkeypatch.setattr(
        worktree_author,
        "resolve_worktrees_prefix",
        lambda *_a, **_k: ["/fake/agent-worktrees"],
    )
    monkeypatch.setattr(
        worktree_author,
        "run_command",
        lambda *_a, **_k: pytest.fail("shadow_only worktree create/merge must refuse before run_command"),
    )

    create_ns = argparse.Namespace(
        command="create", title="Fix", body=None, body_file=None, repo="octo/app",
        branch=None, topic=None, config=None, draft=False, new=False, no_open=False,
        no_attribution=False, confirm_fork=False, dry_run=False, json=True,
        base=None, source_workspace=None, expected_head=None, key="",
        worktree_id=None, claimant_dir=None, allow_mentions=False,
    )
    assert worktree_author.run_worktree_create(create_ns) == 1
    assert SHADOW_ONLY_ERROR_CODE in json.loads(capsys.readouterr().out)["error"]

    merge_ns = argparse.Namespace(
        command="merge", repo="octo/app", number=None, all=True, now=True,
        consent=False, dry_run=False, json=True, method_explicit=False,
        auto=False, delete_branch=False, key="", config=None, claimant_dir=None,
    )
    assert worktree_author.run_worktree_merge(merge_ns) == 1
    assert SHADOW_ONLY_ERROR_CODE in json.loads(capsys.readouterr().out)["error"]


def test_worktree_create_honors_auto_open_and_new_branch_destination_semantics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import subprocess as _sp
    from agent_pull_requests import repo_config

    # 1) pr.auto_open: false keeps worktree create branch-only even under shadow_only.
    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    ran_cmds: list[list[str]] = []

    def _fake_run(argv: list[str], **_k: Any) -> _sp.CompletedProcess[str]:
        ran_cmds.append(list(argv))
        return _sp.CompletedProcess(argv, 0, stdout='{"pushed": true, "pr_opened": false}\n', stderr="")

    monkeypatch.setattr(
        worktree_author,
        "resolve_worktrees_prefix",
        lambda *_a, **_k: ["/fake/agent-worktrees"],
    )
    monkeypatch.setattr(worktree_author, "run_command", _fake_run)
    monkeypatch.setattr(
        repo_config,
        "resolve_repo_config",
        lambda *_a, **_k: ResolvedRepoConfig(
            repo="octo/live-default", protocol="github", perspective="author",
            auto_open=False, shadow_only=True, source="inrepo",
        ),
    )
    base_create = dict(
        command="create", title="Branch only", body=None, body_file=None, repo=None,
        branch=None, topic=None, config=None, draft=False, new=False, no_open=False,
        no_attribution=False, confirm_fork=False, dry_run=False, json=True,
        base=None, source_workspace=None, expected_head=None, key="",
        worktree_id=None, claimant_dir=str(tmp_path), allow_mentions=False,
    )
    assert worktree_author.run_worktree_create(argparse.Namespace(**base_create)) == 0
    assert len(ran_cmds) == 1
    capsys.readouterr()

    # 2) create --new and create --branch <fresh> with explicit multi-repo --config
    #    target the live default repo rather than inheriting the active foreign shadow PR.
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    ran_cmds.clear()
    multi_cfg = tmp_path / "multi.yaml"
    multi_cfg.write_text(
        "repo_name: live-app\n"
        "repos:\n"
        "  live-app:\n"
        "    remote_url: https://github.com/octo/live-default.git\n"
        "    pr:\n"
        "      provider: github\n"
        "      auto_open: true\n"
        "      shadow_only: false\n"
        "  foreign:\n"
        "    remote_url: https://github.com/octo/foreign-shadow.git\n"
        "    pr:\n"
        "      provider: github\n"
        "      auto_open: true\n"
        "      shadow_only: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        worktree_author,
        "resolve_active_pr_info",
        lambda *_a, **_k: ("octo/foreign-shadow", "pr/old-foreign", False),
    )
    assert worktree_author.run_worktree_create(
        argparse.Namespace(**{**base_create, "config": str(multi_cfg), "new": True}),
    ) == 0
    assert len(ran_cmds) == 1
    capsys.readouterr()

    assert worktree_author.run_worktree_create(
        argparse.Namespace(**{**base_create, "config": str(multi_cfg), "branch": "pr/fresh"}),
    ) == 0
    assert len(ran_cmds) == 2
    capsys.readouterr()

    # Reusing the active open foreign shadow PR (no --new, matching/omitted --branch) still blocks.
    assert worktree_author.run_worktree_create(
        argparse.Namespace(**{**base_create, "config": str(multi_cfg)}),
    ) == 1
    assert SHADOW_ONLY_ERROR_CODE in json.loads(capsys.readouterr().out)["error"]
    assert len(ran_cmds) == 2


def test_worktree_writes_without_repo_or_config_use_local_tracking_yaml_zero_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import repo_config
    from agent_pull_requests.shadow_only import (
        ShadowOnlyMutationBlockedError,
        preflight_native_mutation,
    )

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    wt_dir = tmp_path / "app.worktrees" / "wt-1234"
    (wt_dir / ".git").mkdir(parents=True)
    proj_dir = tmp_path / ".myproj"
    (proj_dir / "worktrees").mkdir(parents=True)
    rec_file = proj_dir / "worktrees" / "wt-1234.yaml"

    monkeypatch.setattr(repo_config, "_resolve_worktrees_root", lambda *_a, **_k: (tmp_path, "legacy"))
    monkeypatch.setattr(repo_config, "_project_config_dir", lambda *_a, **_k: proj_dir)
    monkeypatch.setattr(
        worktree_author,
        "resolve_active_pr",
        lambda *_a, **_k: pytest.fail("local tracking YAML must resolve active PR with zero subprocesses"),
    )

    configs = {
        "": ResolvedRepoConfig(repo="octo/checkout-live", protocol="github", perspective="author", shadow_only=False, project="myproj", source="inrepo"),
        "octo/foreign-shadow": ResolvedRepoConfig(repo="octo/foreign-shadow", protocol="github", perspective="reviewer", shadow_only=True, project="myproj", source="inrepo"),
        "octo/foreign-live": ResolvedRepoConfig(repo="octo/foreign-live", protocol="github", perspective="reviewer", shadow_only=False, project="myproj", source="inrepo"),
    }
    monkeypatch.setattr(repo_config, "resolve_repo_config", lambda repo, **_k: configs[repo])

    # 1) Live checkout + foreign shadow-only tracked PR -> blocked with 0 subprocesses.
    rec_file.write_text(
        "prs:\n  - repo: octo/foreign-shadow\n    branch: pr/a\n    state: open\n    number: 12\n",
        encoding="utf-8",
    )
    ns_rev = argparse.Namespace(
        command="review", repo=None, config=None, dry_run=False,
        claimant_dir=str(wt_dir), event="APPROVED", worktree_id=None, project=None,
    )
    with pytest.raises(ShadowOnlyMutationBlockedError):
        preflight_native_mutation(ns_rev, launch=["/fake/agent-worktrees"])

    # 2) Shadow checkout + foreign live tracked PR -> allowed with 0 subprocesses.
    configs[""] = ResolvedRepoConfig(repo="octo/checkout-shadow", protocol="github", perspective="author", shadow_only=True, project="myproj", source="inrepo")
    rec_file.write_text(
        "prs:\n  - repo: octo/foreign-live\n    branch: pr/b\n    state: open\n    number: 13\n",
        encoding="utf-8",
    )
    preflight_native_mutation(ns_rev, launch=["/fake/agent-worktrees"])

    # 3) Legacy single-pr mapping and state=active are treated as live destinations.
    configs[""] = ResolvedRepoConfig(repo="octo/checkout-live", protocol="github", perspective="author", shadow_only=False, project="myproj", source="inrepo")
    rec_file.write_text(
        "pr:\n  repo: octo/foreign-shadow\n  branch: pr/legacy\n  state: active\n  number: 14\n",
        encoding="utf-8",
    )
    with pytest.raises(ShadowOnlyMutationBlockedError):
        preflight_native_mutation(ns_rev, launch=["/fake/agent-worktrees"])
    ns_create = argparse.Namespace(
        command="create", repo=None, config=None, dry_run=False, no_open=False,
        new=False, branch=None, claimant_dir=str(wt_dir), worktree_id=None, project=None,
    )
    configs[""] = ResolvedRepoConfig(repo="octo/checkout-live", protocol="github", perspective="author", auto_open=True, shadow_only=False, project="myproj", source="inrepo")
    with pytest.raises(ShadowOnlyMutationBlockedError):
        preflight_native_mutation(ns_create, launch=["/fake/agent-worktrees"], worktree_create=True)

    # 4) Selected --project is forwarded to resolve_repo_config outside a checkout.
    seen_projects: list[str | None] = []

    def _capture_project(repo: str, **kw: Any) -> ResolvedRepoConfig:
        seen_projects.append(kw.get("project"))
        return ResolvedRepoConfig(
            repo=repo or "octo/proj-shadow", protocol="github", perspective="author",
            shadow_only=(kw.get("project") == "fenced-proj"), project=str(kw.get("project") or ""), source="project",
        )

    monkeypatch.setattr(repo_config, "resolve_repo_config", _capture_project)
    ns_proj = argparse.Namespace(
        command="review", repo=None, config=None, dry_run=False,
        claimant_dir=str(tmp_path), event="APPROVED", worktree_id=None, project="fenced-proj",
    )
    with pytest.raises(ShadowOnlyMutationBlockedError):
        preflight_native_mutation(ns_proj)
    assert "fenced-proj" in seen_projects

    # 5) Native delegated create (worktree_create=False) never honors --no-open bypass;
    #    abandon --creation (local reservation cancel) stays allowed under shadow_only.
    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    ns_native_create = argparse.Namespace(
        command="create", repo="octo/app", config=None, dry_run=False, no_open=True,
        head="feat", claimant_dir=None, project=None,
    )
    with pytest.raises(ShadowOnlyMutationBlockedError):
        preflight_native_mutation(ns_native_create, worktree_create=False)

    ns_abandon_creation = argparse.Namespace(
        command="abandon", repo=None, config=None, dry_run=False,
        creation="pr-local-123", reason="cancel unpublished", claimant_dir=None, project=None,
    )
    preflight_native_mutation(ns_abandon_creation)

    # 6) Legacy single-pr record with no per-PR repo inherits record-level repo;
    #    two live PRs match explicit --branch; unqualified merge --all uses project policy.
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    monkeypatch.setattr(repo_config, "resolve_repo_config", lambda repo, **_k: configs[repo])
    configs[""] = ResolvedRepoConfig(repo="octo/checkout-live", protocol="github", perspective="author", auto_open=True, shadow_only=False, project="myproj", source="inrepo")
    rec_file.write_text(
        "repo: octo/foreign-shadow\npr:\n  branch: pr/legacy-top\n  state: open\n  number: 15\n",
        encoding="utf-8",
    )
    with pytest.raises(ShadowOnlyMutationBlockedError):
        preflight_native_mutation(ns_rev, launch=["/fake/agent-worktrees"])

    rec_file.write_text(
        "prs:\n"
        "  - repo: octo/foreign-shadow\n    branch: pr/older-shadow\n    state: open\n    number: 16\n"
        "  - repo: octo/foreign-live\n    branch: pr/newer-live\n    state: open\n    number: 17\n",
        encoding="utf-8",
    )
    ns_create_older = argparse.Namespace(
        command="create", repo=None, config=None, dry_run=False, no_open=False,
        new=False, branch="pr/older-shadow", claimant_dir=str(wt_dir), worktree_id=None, project=None,
    )
    with pytest.raises(ShadowOnlyMutationBlockedError):
        preflight_native_mutation(ns_create_older, launch=["/fake/agent-worktrees"], worktree_create=True)

    # Unqualified merge --all uses project policy, not active PR's foreign repo:
    # - live project + active foreign shadow PR -> allowed
    rec_file.write_text(
        "prs:\n  - repo: octo/foreign-shadow\n    branch: pr/a\n    state: open\n    number: 18\n",
        encoding="utf-8",
    )
    ns_merge_all = argparse.Namespace(
        command="merge", repo=None, all=True, config=None, dry_run=False,
        claimant_dir=str(wt_dir), worktree_id=None, project=None,
    )
    preflight_native_mutation(ns_merge_all, launch=["/fake/agent-worktrees"])

    # - shadow project + active foreign live PR -> blocked
    configs[""] = ResolvedRepoConfig(repo="octo/checkout-shadow", protocol="github", perspective="author", shadow_only=True, project="myproj", source="inrepo")
    rec_file.write_text(
        "prs:\n  - repo: octo/foreign-live\n    branch: pr/b\n    state: open\n    number: 19\n",
        encoding="utf-8",
    )
    with pytest.raises(ShadowOnlyMutationBlockedError):
        preflight_native_mutation(ns_merge_all, launch=["/fake/agent-worktrees"])

    # 7) Moved/renamed linked worktree reads Git administrative ID from .git file pointer.
    moved_wt = tmp_path / "renamed-checkout"
    moved_wt.mkdir()
    gitdir_target = tmp_path / "anchor" / ".git" / "worktrees" / "wt-1234"
    gitdir_target.mkdir(parents=True)
    (moved_wt / ".git").write_text(f"gitdir: {gitdir_target}\n", encoding="utf-8")
    configs[""] = ResolvedRepoConfig(repo="octo/checkout-live", protocol="github", perspective="author", shadow_only=False, project="myproj", source="inrepo")
    rec_file.write_text(
        "prs:\n  - repo: octo/foreign-shadow\n    branch: pr/moved\n    state: open\n    number: 20\n",
        encoding="utf-8",
    )
    ns_moved = argparse.Namespace(
        command="review", repo=None, config=None, dry_run=False,
        claimant_dir=str(moved_wt), event="APPROVED", worktree_id=None, project=None,
    )
    with pytest.raises(ShadowOnlyMutationBlockedError):
        preflight_native_mutation(ns_moved, launch=["/fake/agent-worktrees"])

    # 8) Fork bootstrap is fenced independently even with --no-open --confirm-fork or auto_open=False.
    configs[""] = ResolvedRepoConfig(
        repo="octo/fork-shadow", protocol="github", perspective="author",
        auto_open=False, fork_enabled=True, shadow_only=True, project="myproj", source="inrepo",
    )
    ns_fork_no_open = argparse.Namespace(
        command="create", repo=None, config=None, dry_run=False, no_open=True,
        confirm_fork=True, new=True, branch=None, claimant_dir=str(wt_dir), worktree_id=None, project=None,
    )
    with pytest.raises(ShadowOnlyMutationBlockedError):
        preflight_native_mutation(ns_fork_no_open, launch=["/fake/agent-worktrees"], worktree_create=True)
    ns_fork_auto_off = argparse.Namespace(
        command="create", repo=None, config=None, dry_run=False, no_open=False,
        confirm_fork=False, new=True, branch=None, claimant_dir=str(wt_dir), worktree_id=None, project=None,
    )
    with pytest.raises(ShadowOnlyMutationBlockedError):
        preflight_native_mutation(ns_fork_auto_off, launch=["/fake/agent-worktrees"], worktree_create=True)


def test_real_resolver_foreign_pr_under_explicit_project_enforces_destination_shadow_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests.shadow_only import (
        ShadowOnlyMutationBlockedError,
        preflight_native_mutation,
    )

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    fake_home = tmp_path / "home"
    wt_home = fake_home / ".agent-worktrees"
    wt_home.mkdir(parents=True)
    (wt_home / "repos.yaml").write_text(
        "repos:\n"
        "  liveproj:\n"
        "    url: https://github.com/octo/live-proj.git\n"
        "    anchor: " + str(tmp_path / "live-anchor") + "\n"
        "  shadowproj:\n"
        "    url: https://github.com/octo/foreign-shadow.git\n"
        "    anchor: " + str(tmp_path / "shadow-anchor") + "\n",
        encoding="utf-8",
    )
    (fake_home / ".liveproj" / "worktrees").mkdir(parents=True)
    (fake_home / ".liveproj" / "config.yaml").write_text(
        "pr:\n  provider: github\n  shadow_only: false\n", encoding="utf-8",
    )
    (fake_home / ".shadowproj").mkdir(parents=True)
    (fake_home / ".shadowproj" / "config.yaml").write_text(
        "pr:\n  provider: github\n  shadow_only: true\n", encoding="utf-8",
    )
    (fake_home / ".liveproj" / "worktrees" / "wt-9999.yaml").write_text(
        "prs:\n  - repo: octo/foreign-shadow\n    branch: pr/x\n    state: open\n    number: 21\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_HOME", str(fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(wt_home))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    ns = argparse.Namespace(
        command="review", repo=None, config=None, dry_run=False,
        claimant_dir=str(tmp_path), event="APPROVED", worktree_id="wt-9999", project="liveproj",
    )
    with pytest.raises(ShadowOnlyMutationBlockedError):
        preflight_native_mutation(ns)

    # 2) Explicit YAML `pr.shadow_only: null` is rejected through resolve_repo_config (not silently dropped).
    (fake_home / ".nullproj").mkdir(parents=True)
    (fake_home / ".nullproj" / "config.yaml").write_text(
        "pr:\n  provider: github\n  shadow_only: null\n", encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        "repos:\n"
        "  nullproj:\n"
        "    url: https://github.com/octo/null-proj.git\n"
        "    anchor: " + str(tmp_path / "null-anchor") + "\n",
        encoding="utf-8",
    )
    from agent_pull_requests.repo_config import resolve_repo_config

    with pytest.raises(ValueError, match="pr.shadow_only must be a boolean"):
        resolve_repo_config("octo/null-proj", cwd=tmp_path)

    # 3) Role-enabled fork (base fork.enabled=false, roles.contributor.fork.enabled=true)
    #    still fences worktree create --no-open / auto_open=false.
    (fake_home / ".rolefork").mkdir(parents=True)
    (fake_home / ".rolefork" / "config.yaml").write_text(
        "pr:\n"
        "  provider: github\n"
        "  auto_open: false\n"
        "  shadow_only: true\n"
        "  fork:\n"
        "    enabled: false\n"
        "  roles:\n"
        "    contributor:\n"
        "      fork:\n"
        "        enabled: true\n",
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        "repos:\n"
        "  rolefork:\n"
        "    url: https://github.com/octo/role-fork.git\n"
        "    anchor: " + str(tmp_path / "rf-anchor") + "\n",
        encoding="utf-8",
    )
    ns_role_fork = argparse.Namespace(
        command="create", repo=None, config=None, dry_run=False, no_open=True,
        confirm_fork=False, new=True, branch=None, claimant_dir=str(tmp_path),
        worktree_id=None, project="rolefork",
    )
    with pytest.raises(ShadowOnlyMutationBlockedError):
        preflight_native_mutation(ns_role_fork, worktree_create=True)

    # 4) Worktree status --resolve-threads is fenced before peer dispatch, while ordinary status reads pass.
    import subprocess as _sp

    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    monkeypatch.setattr(
        worktree_author,
        "resolve_worktrees_prefix",
        lambda *_a, **_k: ["/fake/agent-worktrees"],
    )
    ran_status: list[list[str]] = []

    def _fake_status_run(argv: list[str], **_k: Any) -> _sp.CompletedProcess[str]:
        ran_status.append(list(argv))
        return _sp.CompletedProcess(argv, 0, stdout='{"has_pr": true}\n', stderr="")

    monkeypatch.setattr(worktree_author, "run_command", _fake_status_run)
    ns_status_mut = argparse.Namespace(
        command="status", repo=None, number=None, worktree_id=None, all=False,
        no_live=False, threads=True, resolve_threads=True, json=True, out_format=None,
        claimant_dir=str(tmp_path), project=None,
    )
    assert worktree_author.run_worktree_status(ns_status_mut) == 1
    assert ran_status == []

    ns_status_read = argparse.Namespace(**{**vars(ns_status_mut), "resolve_threads": False})
    assert worktree_author.run_worktree_status(ns_status_read) == 0
    assert len(ran_status) == 1

    # 5) OwnedCleanupError from peer pr-status / active-PR lookup propagates intact (never swallowed).
    from agent_procutil.owned_process import OwnedCleanupError

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    shadow_cfg = tmp_path / "shadow-cleanup.yaml"
    shadow_cfg.write_text(
        "repos:\n  app:\n    pr:\n      provider: github\n      auto_open: true\n      shadow_only: true\n",
        encoding="utf-8",
    )
    cleanup_exc = OwnedCleanupError.__new__(OwnedCleanupError)
    Exception.__init__(cleanup_exc, "cleanup unconfirmed")

    def _raise_cleanup(*_a: Any, **_k: Any) -> Any:
        raise cleanup_exc

    monkeypatch.setattr(worktree_author, "resolve_active_pr_info", _raise_cleanup)
    monkeypatch.setattr(worktree_author, "resolve_active_pr", _raise_cleanup)
    ns_create_cu = argparse.Namespace(
        command="create", repo=None, config=str(shadow_cfg), dry_run=False, no_open=False,
        confirm_fork=False, new=False, branch=None, claimant_dir=str(tmp_path), worktree_id=None, project=None,
    )
    with pytest.raises(OwnedCleanupError) as exc_create:
        preflight_native_mutation(ns_create_cu, launch=["/fake/agent-worktrees"], worktree_create=True)
    assert exc_create.value is cleanup_exc

    ns_rev_cu = argparse.Namespace(
        command="review", repo=None, config=str(shadow_cfg), dry_run=False,
        claimant_dir=str(tmp_path), event="APPROVED", worktree_id=None, project=None,
    )
    with pytest.raises(OwnedCleanupError) as exc_rev:
        preflight_native_mutation(ns_rev_cu, launch=["/fake/agent-worktrees"])
    assert exc_rev.value is cleanup_exc

    # 6) Explicit --project overrides repo_name in --config for shadow_only, auto_open, and fork settings.
    conflict_cfg = tmp_path / "conflict-project.yaml"
    conflict_cfg.write_text(
        "repo_name: live\n"
        "repos:\n"
        "  live:\n"
        "    remote_url: https://github.com/octo/live.git\n"
        "    pr:\n"
        "      provider: github\n"
        "      auto_open: false\n"
        "      fork:\n"
        "        enabled: false\n"
        "      shadow_only: false\n"
        "  shadow:\n"
        "    remote_url: https://github.com/octo/shadow.git\n"
        "    pr:\n"
        "      provider: github\n"
        "      auto_open: true\n"
        "      shadow_only: true\n"
        "  shadow-fork:\n"
        "    remote_url: https://github.com/octo/shadow-fork.git\n"
        "    pr:\n"
        "      provider: github\n"
        "      auto_open: false\n"
        "      fork:\n"
        "        enabled: true\n"
        "      shadow_only: true\n",
        encoding="utf-8",
    )
    ns_proj_override = argparse.Namespace(
        command="create", repo=None, config=str(conflict_cfg), dry_run=False, no_open=False,
        confirm_fork=False, new=True, branch=None, claimant_dir=str(tmp_path),
        worktree_id=None, project="shadow",
    )
    with pytest.raises(ShadowOnlyMutationBlockedError):
        preflight_native_mutation(ns_proj_override, worktree_create=True)

    ns_proj_fork = argparse.Namespace(
        command="create", repo=None, config=str(conflict_cfg), dry_run=False, no_open=True,
        confirm_fork=False, new=True, branch=None, claimant_dir=str(tmp_path),
        worktree_id=None, project="shadow-fork",
    )
    with pytest.raises(ShadowOnlyMutationBlockedError):
        preflight_native_mutation(ns_proj_fork, worktree_create=True)



